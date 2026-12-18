"""Operational endpoints that are not tied to a business domain."""

import hmac
import logging

from django.conf import settings
from django.db import connection
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.bookings.services import expire_pending_bookings_batch
from apps.notifications.services import process_email_outbox_batch

logger = logging.getLogger("mystudio.health")


class APIRootAPIView(APIView):
    """Discoverable index of the versioned API surface."""

    authentication_classes = ()
    permission_classes = (AllowAny,)

    @extend_schema(
        tags=["meta"],
        summary="API root",
        description="Lists the available API groups. Useful for smoke checks and clients.",
        responses={200: OpenApiTypes.OBJECT},
        auth=[],
    )
    def get(self, request):
        base = request.build_absolute_uri("/api/v1/")
        return Response(
            {
                "version": settings.API_VERSION,
                "auth": {
                    "login": f"{base}auth/login/",
                    "refresh": f"{base}auth/refresh/",
                    "logout": f"{base}auth/logout/",
                },
                "health": f"{base}health/",
                "studios": f"{base}studios/",
                "equipment": f"{base}equipment/",
                "schema": request.build_absolute_uri("/api/schema/"),
                "docs": request.build_absolute_uri("/api/docs/"),
            }
        )


class HealthCheckAPIView(APIView):
    """Liveness/readiness probe used by deployment platforms."""

    authentication_classes = ()
    permission_classes = (AllowAny,)

    @extend_schema(
        tags=["health"],
        summary="Service health",
        description="Returns the service status and verifies database connectivity.",
        responses={200: OpenApiTypes.OBJECT, 503: OpenApiTypes.OBJECT},
        auth=[],
    )
    def get(self, request):
        checks = {"database": "ok"}
        healthy = True

        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
        except Exception:
            logger.warning("Health check could not reach the database", exc_info=True)
            checks["database"] = "error"
            healthy = False

        payload = {
            "status": "ok" if healthy else "unhealthy",
            "checks": checks,
            "version": settings.API_VERSION,
            "timestamp": timezone.now().isoformat(),
        }
        return Response(
            payload,
            status=status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
        )


class HousekeepingAPIView(APIView):
    """Protected trigger for the two periodic background jobs.

    Hosts such as Render's free tier do not provide cron or shell access, so
    an external scheduler calls this endpoint. Disabled (404) unless
    ``HOUSEKEEPING_TOKEN`` is configured, and the caller must send the same
    value in the ``X-Housekeeping-Token`` header. Excluded from the API schema.
    """

    authentication_classes = ()
    permission_classes = (AllowAny,)

    @extend_schema(exclude=True)
    def post(self, request):
        expected = getattr(settings, "HOUSEKEEPING_TOKEN", "")
        provided = request.headers.get("X-Housekeeping-Token", "")
        if (
            not expected
            or not provided
            or not hmac.compare_digest(
                provided.encode("utf-8"), expected.encode("utf-8")
            )
        ):
            return Response(
                {"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND
            )

        result = {"status": "ok", "expired_bookings": 0, "emails_sent": 0}
        failed_jobs = []

        try:
            result["expired_bookings"] = expire_pending_bookings_batch()
        except Exception:
            logger.exception("Housekeeping: expiring pending bookings failed")
            failed_jobs.append("expire_pending_bookings")

        try:
            result["emails_sent"] = process_email_outbox_batch()
        except Exception:
            logger.exception("Housekeeping: processing the email outbox failed")
            failed_jobs.append("process_email_outbox")

        if failed_jobs:
            result["status"] = "error"
            result["failed_jobs"] = failed_jobs
            return Response(
                result, status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        return Response(result, status=status.HTTP_200_OK)
