"""Tests for the completed-booking sweep."""

from datetime import timedelta

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.bookings.models import Booking, BookingStatus
from apps.bookings.services import complete_past_bookings_batch

pytestmark = pytest.mark.django_db


def make_booking(studio, *, status, start_time, end_time):
    return Booking.objects.create(
        studio=studio,
        customer_full_name="Guest",
        customer_email="guest@example.com",
        customer_phone="+2348012345678",
        start_time=start_time,
        end_time=end_time,
        duration_hours=2,
        studio_hourly_price_kobo=100_000,
        studio_subtotal_kobo=200_000,
        equipment_subtotal_kobo=0,
        total_amount_kobo=200_000,
        status=status,
        payment_hold_expires_at=timezone.now() + timedelta(minutes=10),
        terms_accepted_at=timezone.now(),
    )


def split_time(hours_from_now):
    anchor = timezone.now() + timedelta(hours=hours_from_now)
    start = anchor.replace(minute=0, second=0, microsecond=0)
    return start, start + timedelta(hours=2)


def test_confirmed_bookings_whose_session_ended_become_completed(studio):
    start, end = split_time(-4)
    booking = make_booking(studio, status=BookingStatus.CONFIRMED, start_time=start, end_time=end)

    assert complete_past_bookings_batch() == 1

    booking.refresh_from_db()
    assert booking.status == BookingStatus.COMPLETED


def test_future_confirmed_bookings_are_left_alone(studio):
    start, end = split_time(24)
    booking = make_booking(studio, status=BookingStatus.CONFIRMED, start_time=start, end_time=end)

    assert complete_past_bookings_batch() == 0

    booking.refresh_from_db()
    assert booking.status == BookingStatus.CONFIRMED


@pytest.mark.parametrize(
    "status",
    [BookingStatus.PENDING_PAYMENT, BookingStatus.EXPIRED, BookingStatus.CANCELLED, BookingStatus.COMPLETED],
)
def test_only_confirmed_bookings_are_completed(studio, status):
    start, end = split_time(-4)
    booking = make_booking(studio, status=status, start_time=start, end_time=end)

    assert complete_past_bookings_batch() == 0

    booking.refresh_from_db()
    assert booking.status == status


def test_sweep_is_idempotent(studio):
    start, end = split_time(-4)
    make_booking(studio, status=BookingStatus.CONFIRMED, start_time=start, end_time=end)

    assert complete_past_bookings_batch() == 1
    assert complete_past_bookings_batch() == 0


def test_batch_size_must_be_positive():
    with pytest.raises(ValueError):
        complete_past_bookings_batch(batch_size=0)


def test_management_command_runs_the_sweep(studio, capsys):
    start, end = split_time(-4)
    make_booking(studio, status=BookingStatus.CONFIRMED, start_time=start, end_time=end)

    call_command("complete_past_bookings", "--batch-size=10")

    assert "Marked 1 past booking(s) as completed." in capsys.readouterr().out
