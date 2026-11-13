"""API views for the administrative dashboard.

The dashboard is read-only and aggregates data owned by the bookings, payments
and studios apps. It exposes no models of its own; the queries live in
``apps.dashboard.selectors``.
"""

from datetime import datetime

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.api.permissions import IsAdministrativeStaff
from apps.dashboard import selectors

DATE_PARAMETERS = [
    OpenApiParameter(
        name="start_date",
        description="Inclusive start date (YYYY-MM-DD). Defaults to 30 days ago.",
        required=False,
        type=OpenApiTypes.DATE,
    ),
    OpenApiParameter(
        name="end_date",
        description="Inclusive end date (YYYY-MM-DD). Defaults to today.",
        required=False,
        type=OpenApiTypes.DATE,
    ),
]


class DashboardBaseAPIView(APIView):
    """Shared authentication and date-range parsing for dashboard views."""

    permission_classes = [IsAuthenticated, IsAdministrativeStaff]

    def _date_range(self, request):
        start_default, end_default = selectors.default_period()
        start_date = self._parse_date(
            request.query_params.get("start_date"), start_default, "start_date"
        )
        end_date = self._parse_date(
            request.query_params.get("end_date"), end_default, "end_date"
        )
        if start_date > end_date:
            raise ValidationError(
                {"end_date": "end_date must be on or after start_date."}
            )
        return start_date, end_date

    @staticmethod
    def _parse_date(raw, default, field):
        if not raw:
            return default
        try:
            return datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            raise ValidationError({field: "Use YYYY-MM-DD."})


class DashboardSummaryAPIView(DashboardBaseAPIView):
    """Headline bookings, revenue and operations metrics."""

    @extend_schema(
        tags=["Dashboard"],
        summary="Dashboard summary",
        parameters=DATE_PARAMETERS,
        responses={200: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        start_date, end_date = self._date_range(request)
        return Response(
            selectors.get_summary(start_date=start_date, end_date=end_date),
            status=status.HTTP_200_OK,
        )


class DashboardRevenueAPIView(DashboardBaseAPIView):
    """Charged and refunded revenue grouped by day or month."""

    @extend_schema(
        tags=["Dashboard"],
        summary="Revenue over time",
        parameters=DATE_PARAMETERS
        + [
            OpenApiParameter(
                name="group_by",
                description="Group results by 'day' (default) or 'month'.",
                required=False,
                type=OpenApiTypes.STR,
                enum=["day", "month"],
            )
        ],
        responses={200: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        start_date, end_date = self._date_range(request)
        group_by = request.query_params.get("group_by", "day")
        if group_by not in ("day", "month"):
            raise ValidationError({"group_by": "Use 'day' or 'month'."})

        return Response(
            selectors.get_revenue_series(
                start_date=start_date,
                end_date=end_date,
                group_by=group_by,
            ),
            status=status.HTTP_200_OK,
        )
