"""Administrative dashboard endpoint tests."""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.bookings.models import BlockedSlot, Booking, BookingStatus
from apps.bookings.utils import make_aware_datetime
from apps.payments.models import Payment, PaymentStatus

pytestmark = pytest.mark.django_db

SUMMARY_URL = "/api/v1/dashboard/summary/"
REVENUE_URL = "/api/v1/dashboard/revenue/"


@pytest.fixture
def staff_client(admin_user):
    client = APIClient()
    access = RefreshToken.for_user(admin_user).access_token
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    return client


def _booking(studio, *, status=BookingStatus.CONFIRMED, email="guest@example.com", **overrides):
    tomorrow = timezone.localdate() + timedelta(days=1)
    start = make_aware_datetime(tomorrow, 10)
    end = make_aware_datetime(tomorrow, 12)
    payload = {
        "studio": studio,
        "customer_full_name": "Guest",
        "customer_email": email,
        "customer_phone": "+2348012345678",
        "start_time": start,
        "end_time": end,
        "duration_hours": 2,
        "studio_hourly_price_kobo": 100_000,
        "studio_subtotal_kobo": 200_000,
        "equipment_subtotal_kobo": 0,
        "total_amount_kobo": 200_000,
        "status": status,
        "payment_hold_expires_at": timezone.now() + timedelta(minutes=10),
        "terms_accepted_at": timezone.now(),
    }
    payload.update(overrides)
    return Booking.objects.create(**payload)


def _payment(booking, reference, *, status, amount_kobo=200_000, paid_at=None, refunded_at=None):
    return Payment.objects.create(
        booking=booking,
        paystack_reference=reference,
        amount_kobo=amount_kobo,
        status=status,
        paid_at=paid_at,
        refunded_at=refunded_at,
    )


def test_summary_aggregates_bookings_revenue_and_operations(staff_client, studio):
    confirmed = _booking(studio)
    _booking(studio, status=BookingStatus.PENDING_PAYMENT, email="pending@example.com")
    _booking(studio, status=BookingStatus.COMPLETED, email="done@example.com")
    _booking(studio, status=BookingStatus.CANCELLED, email="cancelled@example.com")
    _booking(studio, status=BookingStatus.EXPIRED, email="expired@example.com")

    now = timezone.now()
    _payment(confirmed, "PY-SUCCESS", status=PaymentStatus.SUCCESS, paid_at=now)
    _payment(
        confirmed,
        "PY-REVIEW",
        status=PaymentStatus.REQUIRES_REVIEW,
        amount_kobo=100_000,
        paid_at=now,
    )
    _payment(
        confirmed,
        "PY-REFUND",
        status=PaymentStatus.REFUNDED,
        amount_kobo=50_000,
        paid_at=now,
        refunded_at=now,
    )
    start = timezone.now().replace(minute=0, second=0, microsecond=0)
    BlockedSlot.objects.create(
        studio=studio,
        start_time=start,
        end_time=start + timedelta(hours=1),
        reason="Maintenance",
    )

    response = staff_client.get(SUMMARY_URL)

    assert response.status_code == 200
    payload = response.data
    assert payload["bookings"]["total"] == 5
    assert payload["bookings"]["confirmed"] == 1
    assert payload["bookings"]["pending_payment"] == 1
    assert payload["bookings"]["completed"] == 1
    assert payload["bookings"]["cancelled"] == 1
    assert payload["bookings"]["expired"] == 1
    assert payload["revenue"]["gross_kobo"] == 350_000
    assert payload["revenue"]["refunded_kobo"] == 50_000
    assert payload["revenue"]["net_kobo"] == 300_000
    assert payload["operations"]["payments_awaiting_review"] == 1
    assert payload["operations"]["active_studios"] == 1
    assert payload["operations"]["blocked_slots"] == 1


def test_summary_respects_the_date_range(staff_client, studio):
    booking = _booking(studio)
    Booking.objects.filter(pk=booking.pk).update(
        created_at=timezone.now() - timedelta(days=90)
    )

    response = staff_client.get(SUMMARY_URL)

    assert response.status_code == 200
    assert response.data["bookings"]["total"] == 0


def test_dashboard_requires_an_administrative_staff_account(api_client, auth_client):
    assert api_client.get(SUMMARY_URL).status_code in (401, 403)
    # A regular authenticated account is not staff, so it is rejected too.
    assert auth_client.get(SUMMARY_URL).status_code == 403


def test_invalid_dates_return_400(staff_client):
    assert staff_client.get(SUMMARY_URL, {"start_date": "nope"}).status_code == 400
    response = staff_client.get(
        SUMMARY_URL, {"start_date": "2026-11-10", "end_date": "2026-11-01"}
    )
    assert response.status_code == 400


def test_revenue_is_grouped_by_day(staff_client, studio):
    booking = _booking(studio)
    today = timezone.localdate()
    yesterday = today - timedelta(days=1)
    _payment(
        booking,
        "PY-DAY-1",
        status=PaymentStatus.SUCCESS,
        amount_kobo=100_000,
        paid_at=timezone.now() - timedelta(days=1),
    )
    _payment(
        booking,
        "PY-DAY-2",
        status=PaymentStatus.SUCCESS,
        amount_kobo=200_000,
        paid_at=timezone.now(),
    )
    _payment(
        booking,
        "PY-DAY-REFUND",
        status=PaymentStatus.REFUNDED,
        amount_kobo=40_000,
        paid_at=timezone.now() - timedelta(days=1),
        refunded_at=timezone.now(),
    )

    response = staff_client.get(
        REVENUE_URL,
        {
            "start_date": yesterday.isoformat(),
            "end_date": today.isoformat(),
            "group_by": "day",
        },
    )

    assert response.status_code == 200
    assert response.data["group_by"] == "day"
    by_period = {row["period"]: row for row in response.data["results"]}
    assert by_period[yesterday.isoformat()]["gross_kobo"] == 140_000
    assert by_period[yesterday.isoformat()]["refunded_kobo"] == 0
    assert by_period[today.isoformat()]["gross_kobo"] == 200_000
    assert by_period[today.isoformat()]["refunded_kobo"] == 40_000
    assert by_period[today.isoformat()]["net_kobo"] == 160_000


def test_revenue_can_be_grouped_by_month(staff_client, studio):
    booking = _booking(studio)
    _payment(
        booking,
        "PY-MONTH",
        status=PaymentStatus.SUCCESS,
        paid_at=timezone.now(),
    )

    response = staff_client.get(REVENUE_URL, {"group_by": "month"})

    assert response.status_code == 200
    assert response.data["group_by"] == "month"
    assert response.data["results"]
    assert response.data["results"][0]["period"] == timezone.localdate().strftime("%Y-%m")


def test_invalid_group_by_returns_400(staff_client):
    response = staff_client.get(REVENUE_URL, {"group_by": "week"})

    assert response.status_code == 400
