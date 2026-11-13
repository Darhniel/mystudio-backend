"""Read queries for bookings and blocked slots.

These functions are pure: they take inputs, return data, and never mutate state.
They are used by the service layer for validation and by the API layer for
public availability endpoints.

Availability is computed in two bulk queries (bookings and blocks) and then
filtered in memory, rather than issuing one ``EXISTS`` query per candidate
slot. A day has at most a handful of hours, so this is both simpler and
materially cheaper.
"""

from datetime import date, datetime, time, timedelta

from django.db import models
from django.utils import timezone

from apps.bookings.models import BlockedSlot, Booking, BookingEquipment, BookingStatus
from apps.bookings.utils import MAX_BOOKING_DURATION_HOURS, studio_operating_hours
from apps.studios.models import Studio


def _active_booking_filter(now, *, prefix: str = ""):
    """Q object matching bookings that currently hold inventory.

    ``prefix`` is ``"booking__"`` when filtering through ``BookingEquipment``.
    """
    return models.Q(**{f"{prefix}status": BookingStatus.CONFIRMED}) | models.Q(
        **{
            f"{prefix}status": BookingStatus.PENDING_PAYMENT,
            f"{prefix}payment_hold_expires_at__gt": now,
        }
    )


def get_studio_availability_slots(
    *, studio: Studio, date: date, duration_hours: int = 1
) -> list[dict]:
    """Return every candidate slot for a date with its availability.

    Each entry is ``{"start_time": "HH:MM", "end_time": "HH:MM",
    "available": bool}``. Slots that do not fit inside the studio's operating
    hours are omitted entirely; slots that fit but are occupied are returned
    with ``available=False`` so the frontend can show them greyed out.
    """
    if duration_hours < 1 or duration_hours > MAX_BOOKING_DURATION_HOURS:
        return []

    open_hour, close_hour = studio_operating_hours(studio)
    latest_start_hour = close_hour - duration_hours
    if latest_start_hour < open_hour:
        return []

    tz = timezone.get_current_timezone()
    day_start = timezone.make_aware(
        datetime.combine(date, time(open_hour, 0)), tz
    )
    day_end = timezone.make_aware(datetime.combine(date, time(close_hour, 0)), tz)
    now = timezone.now()

    busy_periods = list(
        Booking.objects.filter(
            studio=studio,
            start_time__lt=day_end,
            end_time__gt=day_start,
        )
        .filter(_active_booking_filter(now))
        .values_list("start_time", "end_time")
    )
    busy_periods.extend(
        BlockedSlot.objects.filter(
            studio=studio,
            start_time__lt=day_end,
            end_time__gt=day_start,
        ).values_list("start_time", "end_time")
    )

    slots = []
    for hour in range(open_hour, latest_start_hour + 1):
        slot_start = timezone.make_aware(
            datetime.combine(date, time(hour, 0)), tz
        )
        slot_end = slot_start + timedelta(hours=duration_hours)
        has_conflict = any(
            busy_start < slot_end and busy_end > slot_start
            for busy_start, busy_end in busy_periods
        )
        slots.append(
            {
                "start_time": f"{hour:02d}:00",
                "end_time": f"{hour + duration_hours:02d}:00",
                "available": not has_conflict,
            }
        )

    return slots


def get_studio_availability(
    *, studio: Studio, date: date, duration_hours: int = 1
) -> list[str]:
    """Return the available start times (``HH:MM``) for a date and duration.

    Kept as a convenience wrapper over :func:`get_studio_availability_slots`
    for callers that only need the bookable start times.
    """
    return [
        slot["start_time"]
        for slot in get_studio_availability_slots(
            studio=studio, date=date, duration_hours=duration_hours
        )
        if slot["available"]
    ]


def get_overlapping_bookings(
    *, studio: Studio, start_time: datetime, end_time: datetime, exclude_booking_id=None
):
    """Return bookings that overlap with the given time range.

    Only considers bookings that hold inventory: confirmed or unexpired pending.
    Uses the overlap condition: new_start < existing_end AND new_end > existing_start.
    """
    now = timezone.now()
    overlapping_bookings = Booking.objects.filter(
        studio=studio,
        start_time__lt=end_time,
        end_time__gt=start_time,
    ).filter(_active_booking_filter(now))
    if exclude_booking_id is not None:
        overlapping_bookings = overlapping_bookings.exclude(id=exclude_booking_id)
    return overlapping_bookings


def get_overlapping_bookings(
    *, studio: Studio, start_time: datetime, end_time: datetime, exclude_booking_id=None
):
    """Return bookings that overlap with the given time range.

    Only considers bookings that hold inventory: confirmed or unexpired pending.
    Uses the overlap condition: new_start < existing_end AND new_end > existing_start.
    """
    now = timezone.now()
    overlapping_bookings = Booking.objects.filter(
        studio=studio,
        start_time__lt=end_time,
        end_time__gt=start_time,
    ).filter(
        models.Q(status=BookingStatus.CONFIRMED)
        | models.Q(
            status=BookingStatus.PENDING_PAYMENT,
            payment_hold_expires_at__gt=now,
        )
    )
    if exclude_booking_id is not None:
        overlapping_bookings = overlapping_bookings.exclude(id=exclude_booking_id)
    return overlapping_bookings


def get_overlapping_blocks(*, studio: Studio, start_time: datetime, end_time: datetime):
    """Return blocked slots that overlap with the given time range.

    Uses the overlap condition: new_start < existing_end AND new_end > existing_start.
    """
    return BlockedSlot.objects.filter(
        studio=studio,
        start_time__lt=end_time,
        end_time__gt=start_time,
    )


def get_booked_equipment_quantities(
    *,
    equipment_ids: list,
    start_time: datetime,
    end_time: datetime,
    exclude_booking_id=None,
) -> dict:
    """Return a dict of equipment_id -> total booked quantity for the time range.

    Only counts confirmed bookings and unexpired pending holds. Expired or
    cancelled bookings do not reserve stock.
    """
    now = timezone.now()
    equipment_bookings = BookingEquipment.objects.filter(
        equipment_id__in=equipment_ids,
        booking__start_time__lt=end_time,
        booking__end_time__gt=start_time,
    )
    if exclude_booking_id is not None:
        equipment_bookings = equipment_bookings.exclude(
            booking_id=exclude_booking_id
        )

    lines = (
        equipment_bookings
        .filter(_active_booking_filter(now, prefix="booking__"))
        .values("equipment_id")
        .annotate(total=models.Sum("quantity"))
    )

    return {str(line["equipment_id"]): line["total"] or 0 for line in lines}
