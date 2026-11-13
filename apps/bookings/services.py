"""Write-side business logic for bookings.

The HTTP layer validates shapes and permissions; this module owns the rules
that must also hold for management commands, admin actions and future workers.
All inventory checks and price calculations happen inside a transaction with
row-level locks to prevent double-booking and overbooking.
"""

import logging
from datetime import datetime, time, timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.bookings.models import (
    BlockedSlot,
    Booking,
    BookingEquipment,
    BookingStatus,
)
from apps.bookings.selectors import (
    get_booked_equipment_quantities,
    get_overlapping_blocks,
    get_overlapping_bookings,
)
from apps.bookings.utils import (
    max_booking_duration_hours,
    studio_operating_hours,
)
from apps.equipment.models import Equipment
from apps.studios.models import Studio

from apps.notifications.services import queue_email_task

logger = logging.getLogger("mystudio.bookings")

PENDING_HOLD_MINUTES = 10


def _build_payment_url(booking: Booking) -> str:
    """Return the frontend payment URL for a freshly created booking.

    The guest has no account, so the link must carry everything needed to
    resume the checkout: the public reference and the high-entropy access
    token. Without the token the payment endpoints reject the request.
    """
    base_url = getattr(settings, "PAYSTACK_CALLBACK_URL", "") or ""
    separator = "&" if "?" in base_url else "?"
    query = urlencode({"ref": booking.reference, "token": booking.access_token})
    return f"{base_url}{separator}{query}"


def _validate_booking_times(start_time, end_time, *, studio):
    """Enforce studio hours, whole-hour increments, duration limits, and no past times."""
    now = timezone.now()
    if start_time < now:
        raise ValidationError({"start_time": "Start time cannot be in the past."})

    if start_time.minute != 0 or start_time.second != 0 or start_time.microsecond != 0:
        raise ValidationError({"start_time": "Start time must be exactly on the hour."})
    if end_time.minute != 0 or end_time.second != 0 or end_time.microsecond != 0:
        raise ValidationError({"end_time": "End time must be exactly on the hour."})

    open_hour, close_hour = studio_operating_hours(studio)
    tz = timezone.get_current_timezone()
    open_at = timezone.make_aware(
        datetime.combine(start_time.date(), time(open_hour, 0)), tz
    )
    close_at = timezone.make_aware(
        datetime.combine(start_time.date(), time(close_hour, 0)), tz
    )

    if start_time < open_at or start_time >= close_at:
        raise ValidationError(
            {
                "start_time": (
                    f"Bookings must start between {open_hour:02d}:00 "
                    f"and {close_hour:02d}:00."
                )
            }
        )

    if end_time > close_at:
        raise ValidationError(
            {"end_time": f"Bookings must end at or before {close_hour:02d}:00."}
        )

    duration_seconds = (end_time - start_time).total_seconds()
    if duration_seconds <= 0 or duration_seconds % 3600 != 0:
        raise ValidationError(
            {"end_time": "Booking duration must be at least one whole hour."}
        )

    duration_hours = int(duration_seconds / 3600)
    max_duration = max_booking_duration_hours(studio)
    if duration_hours > max_duration:
        raise ValidationError(
            {
                "end_time": f"Maximum booking duration is {max_duration} hours."
            }
        )


def create_booking(
    *,
    studio: Studio,
    start_time,
    end_time,
    equipment_items: list[dict],
    customer_full_name: str,
    customer_email: str,
    customer_phone: str,
    terms_accepted_at,
    created_by=None,
) -> Booking:
    """Create a booking with concurrency protection and price snapshots.

    Prices are always read from the locked studio and equipment rows, never
    trusted from the frontend. The transaction holds row-level locks on the
    studio and all requested equipment to prevent overlapping bookings and
    equipment overbooking.

    Concurrency strategy:
    1. Lock the studio row first (single row, always locked first).
    2. Lock equipment rows in ID order (consistent ordering prevents deadlocks).
    3. Recheck availability inside the transaction (frontend checks are not trusted).
    4. Calculate prices from locked rows (never trust frontend).
    5. Create booking and equipment lines atomically.
    6. Set payment hold expiration.

    If any step fails, the entire transaction rolls back.
    """
    _validate_booking_times(start_time, end_time, studio=studio)
    duration_hours = int((end_time - start_time).total_seconds() / 3600)

    equipment_ids = [str(item["id"]) for item in equipment_items]

    with transaction.atomic():
        # STEP 1: Lock the studio row to prevent concurrent bookings for the same slot.
        locked_studio = Studio.objects.select_for_update().get(id=studio.id)
        if not locked_studio.is_active:
            raise ValidationError({"studio": "This studio is no longer active."})

        # Re-check against the locked row: operating hours may have changed
        # between the earlier validation and this transaction.
        _validate_booking_times(start_time, end_time, studio=locked_studio)

        # STEP 2: Lock all requested equipment rows in consistent order (by ID).
        # Consistent ordering prevents deadlocks when multiple transactions try to
        # lock the same equipment in different orders.
        locked_equipment = {}
        if equipment_ids:
            eqs = (
                Equipment.objects.select_for_update()
                .filter(id__in=equipment_ids)
                .order_by("id")  # CRITICAL: consistent locking order
            )
            if len(eqs) != len(equipment_ids):
                raise ValidationError(
                    {"equipment": "One or more equipment items not found."}
                )
            for eq in eqs:
                locked_equipment[str(eq.id)] = eq

        # STEP 3: Recheck studio availability inside the transaction.
        # Frontend availability checks are not trusted because another request
        # could have booked the slot between the frontend check and this transaction.
        overlapping_bookings = get_overlapping_bookings(
            studio=locked_studio, start_time=start_time, end_time=end_time
        )
        if overlapping_bookings.exists():
            raise ValidationError({"start_time": "This time slot is already booked."})

        overlapping_blocks = get_overlapping_blocks(
            studio=locked_studio, start_time=start_time, end_time=end_time
        )
        if overlapping_blocks.exists():
            raise ValidationError(
                {"start_time": "This time slot is blocked by administration."}
            )

        # STEP 4: Calculate prices from locked rows (never trust frontend).
        studio_hourly_price_kobo = locked_studio.hourly_rate_kobo
        studio_subtotal_kobo = studio_hourly_price_kobo * duration_hours
        equipment_subtotal_kobo = 0
        booking_equipment_data = []

        # STEP 5: Recheck equipment availability inside the transaction.
        booked_quantities = get_booked_equipment_quantities(
            equipment_ids=equipment_ids, start_time=start_time, end_time=end_time
        )

        for item in equipment_items:
            eq_id = str(item["id"])
            quantity = item["quantity"]

            if not isinstance(quantity, int) or quantity < 1:
                raise ValidationError(
                    {"equipment": "Equipment quantity must be a positive integer."}
                )

            eq = locked_equipment[eq_id]
            if not eq.is_active:
                raise ValidationError(
                    {"equipment": f"Equipment '{eq.name}' is no longer active."}
                )

            booked_qty = booked_quantities.get(eq_id, 0)
            if booked_qty + quantity > eq.stock_quantity:
                raise ValidationError(
                    {
                        "equipment": f"Only {eq.stock_quantity - booked_qty} units of '{eq.name}' available for this time slot."
                    }
                )

            equipment_subtotal_kobo += eq.fixed_price_kobo * quantity
            booking_equipment_data.append(
                {
                    "equipment": eq,
                    "quantity": quantity,
                    "unit_price_kobo": eq.fixed_price_kobo,
                    "subtotal_kobo": eq.fixed_price_kobo * quantity,
                }
            )

        # STEP 6: Calculate total and set payment hold expiration.
        total_amount_kobo = studio_subtotal_kobo + equipment_subtotal_kobo
        payment_hold_expires_at = timezone.now() + timedelta(
            minutes=PENDING_HOLD_MINUTES
        )

        # STEP 7: Create booking record.
        booking = Booking.objects.create(
            studio=locked_studio,
            customer_full_name=customer_full_name,
            customer_email=customer_email,
            customer_phone=customer_phone,
            start_time=start_time,
            end_time=end_time,
            duration_hours=duration_hours,
            studio_hourly_price_kobo=studio_hourly_price_kobo,
            studio_subtotal_kobo=studio_subtotal_kobo,
            equipment_subtotal_kobo=equipment_subtotal_kobo,
            total_amount_kobo=total_amount_kobo,
            status=BookingStatus.PENDING_PAYMENT,
            payment_hold_expires_at=payment_hold_expires_at,
            terms_accepted_at=terms_accepted_at,
            created_by=created_by,
        )

        # STEP 8: Create equipment line items.
        for be_data in booking_equipment_data:
            BookingEquipment.objects.create(
                booking=booking,
                equipment=be_data["equipment"],
                quantity=be_data["quantity"],
                unit_price_kobo=be_data["unit_price_kobo"],
                subtotal_kobo=be_data["subtotal_kobo"],
            )

        transaction.on_commit(
            lambda: queue_email_task(
                event_idempotency_key=f"awaiting_{booking.reference}",
                recipient_email=booking.customer_email,
                notification_type="awaiting_payment",
                booking_reference=booking.reference,
                template_name="awaiting_payment",
                context={
                    "subject": f"Action Required: Complete Payment for Booking {booking.reference}",
                    "customer_name": booking.customer_full_name,
                    "booking_reference": booking.reference,
                    "studio_name": locked_studio.name,
                    "start_time": booking.start_time.strftime("%Y-%m-%d %H:%M"),
                    "end_time": booking.end_time.strftime("%Y-%m-%d %H:%M"),
                    "total_amount_naira": f"{booking.total_amount_kobo / 100:,.2f}",
                    "payment_url": _build_payment_url(booking),
                },
            )
        )
        return booking


def _queue_expired_email(*, reference: str, customer_name: str, email: str) -> None:
    queue_email_task(
        event_idempotency_key=f"expired_{reference}",
        recipient_email=email,
        notification_type="booking_expired",
        booking_reference=reference,
        template_name="expired",
        context={
            "subject": f"Booking Expired: {reference}",
            "customer_name": customer_name,
            "booking_reference": reference,
        },
    )


def _expire_booking(booking_id, now) -> bool:
    """Expire a single booking if it is still an overdue hold.

    Returns ``True`` only when this call actually changed the status, so the
    batch sweep can tell progress from a lost race.
    """
    with transaction.atomic():
        locked_booking = (
            Booking.objects.select_for_update().filter(id=booking_id).first()
        )
        if (
            locked_booking is None
            or locked_booking.status != BookingStatus.PENDING_PAYMENT
            or locked_booking.payment_hold_expires_at is None
            or locked_booking.payment_hold_expires_at > now
        ):
            return False

        locked_booking.status = BookingStatus.EXPIRED
        locked_booking.save(update_fields=["status", "updated_at"])

        reference = locked_booking.reference
        customer_name = locked_booking.customer_full_name
        customer_email = locked_booking.customer_email

        transaction.on_commit(
            lambda: _queue_expired_email(
                reference=reference,
                customer_name=customer_name,
                email=customer_email,
            )
        )

    return True


def expire_pending_bookings_batch(batch_size: int = 100) -> int:
    """Expire pending bookings past their payment hold expiry time.

    Designed to be called by a scheduled task (cron, Celery beat, or the
    ``expire_pending_bookings`` management command) and safe to run repeatedly.

    Safety guarantees:
    - Only expires PENDING_PAYMENT bookings past their expiry time.
    - Never touches CONFIRMED, COMPLETED, or CANCELLED bookings.
    - A booking that raises while expiring is skipped for the remainder of the
      run, so a single bad row can never spin the sweep forever.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    now = timezone.now()
    total_expired = 0
    unprocessable_ids = []

    while True:
        pending = Booking.objects.filter(
            status=BookingStatus.PENDING_PAYMENT,
            payment_hold_expires_at__lte=now,
        )
        if unprocessable_ids:
            pending = pending.exclude(id__in=unprocessable_ids)

        batch = list(pending.order_by("payment_hold_expires_at", "id")[:batch_size])
        if not batch:
            break

        progressed = False
        for booking in batch:
            try:
                if _expire_booking(booking.id, now):
                    total_expired += 1
                    progressed = True
            except Exception:
                # Exclude the row for this run. Without this the same failing
                # row would be selected again immediately and the loop would
                # never terminate.
                unprocessable_ids.append(booking.id)
                progressed = True
                logger.exception(
                    "Failed to expire booking %s; skipping it for this run.",
                    booking.reference,
                )

        if not progressed:
            # Every row was claimed by a concurrent worker or is no longer
            # overdue. Nothing left to do in this run.
            break

    if total_expired:
        logger.info("Expired %s pending bookings.", total_expired)

    return total_expired


def expire_pending_bookings(batch_size: int = 100) -> int:
    """Deprecated alias kept for existing callers; use the batch function."""
    return expire_pending_bookings_batch(batch_size)


def complete_past_bookings_batch(batch_size: int = 100) -> int:
    """Mark confirmed bookings whose session has ended as completed.

    ``CONFIRMED`` means paid and still upcoming/active. Once ``end_time`` has
    passed the booking is historical, so every reporting query can treat
    ``COMPLETED`` as a final state. The sweep is idempotent and safe to run on a
    schedule alongside the expiry sweep.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    now = timezone.now()
    total_completed = 0

    while True:
        booking_ids = list(
            Booking.objects.filter(
                status=BookingStatus.CONFIRMED,
                end_time__lte=now,
            )
            .order_by("end_time", "id")
            .values_list("id", flat=True)[:batch_size]
        )
        if not booking_ids:
            break

        updated = Booking.objects.filter(
            id__in=booking_ids,
            status=BookingStatus.CONFIRMED,
            end_time__lte=now,
        ).update(status=BookingStatus.COMPLETED, updated_at=now)
        total_completed += updated

        # A concurrent sweep may have claimed the rows; stop rather than spin.
        if updated == 0 or len(booking_ids) < batch_size:
            break

    if total_completed:
        logger.info("Completed %s past bookings.", total_completed)

    return total_completed


def _queue_cancelled_email(
    *, reference: str, customer_name: str, email: str, reason: str
) -> None:
    queue_email_task(
        event_idempotency_key=f"cancelled_{reference}",
        recipient_email=email,
        notification_type="booking_cancelled",
        booking_reference=reference,
        template_name="cancelled",
        context={
            "subject": f"Booking Cancelled: {reference}",
            "customer_name": customer_name,
            "booking_reference": reference,
            "cancellation_reason": reason or "Administrative cancellation",
        },
    )


def _queue_refund_review_email(*, booking: Booking, payment, reason: str) -> None:
    ops_email = getattr(
        settings, "MYSTUDIO_OPERATIONS_EMAIL", "operations@mystudio.ng"
    )
    queue_email_task(
        event_idempotency_key=f"admin_refund_{booking.reference}_{payment.pk}",
        recipient_email=ops_email,
        notification_type="admin_requires_review",
        booking_reference=booking.reference,
        payment_reference=payment.paystack_reference,
        template_name="requires_review_admin",
        context={
            "subject": f"ACTION REQUIRED: Refund Review for {booking.reference}",
            "booking_reference": booking.reference,
            "customer_name": booking.customer_full_name,
            "customer_email": booking.customer_email,
            "total_amount_naira": f"{payment.amount_kobo / 100:,.2f}",
            "review_reason": reason,
        },
    )


def cancel_booking(*, booking: Booking, reason: str = "", cancelled_by=None) -> Booking:
    """Cancel a booking administratively.

    The cancellation reason and actor are persisted on the booking (not just
    logged) and a successful payment is moved to ``REQUIRES_REVIEW`` so the
    refund cannot be silently forgotten.

    Refunds themselves are executed from the payments app.
    """
    from apps.payments.models import PaymentStatus

    now = timezone.now()

    with transaction.atomic():
        locked_booking = (
            Booking.objects.select_for_update().filter(id=booking.id).first()
        )
        if locked_booking is None:
            raise ValidationError({"booking": "Booking not found."})

        if locked_booking.status in (BookingStatus.EXPIRED, BookingStatus.CANCELLED):
            raise ValidationError(
                {"status": "This booking is already cancelled or expired."}
            )
        if locked_booking.status == BookingStatus.COMPLETED:
            raise ValidationError(
                {"status": "Completed bookings cannot be cancelled."}
            )

        locked_booking.status = BookingStatus.CANCELLED
        locked_booking.cancellation_reason = reason
        locked_booking.cancelled_by = cancelled_by
        locked_booking.cancelled_at = now
        locked_booking.save(
            update_fields=[
                "status",
                "cancellation_reason",
                "cancelled_by",
                "cancelled_at",
                "updated_at",
            ]
        )

        paid_payment = (
            locked_booking.payments.select_for_update()
            .filter(status=PaymentStatus.SUCCESS)
            .order_by("-created_at")
            .first()
        )
        if paid_payment is not None:
            paid_payment.status = PaymentStatus.REQUIRES_REVIEW
            paid_payment.review_reason = (
                "Booking cancelled after payment; refund required."
            )
            paid_payment.save(
                update_fields=["status", "review_reason", "updated_at"]
            )

        reference = locked_booking.reference
        customer_name = locked_booking.customer_full_name
        customer_email = locked_booking.customer_email

        transaction.on_commit(
            lambda: _queue_cancelled_email(
                reference=reference,
                customer_name=customer_name,
                email=customer_email,
                reason=reason,
            )
        )

        if paid_payment is not None:
            transaction.on_commit(
                lambda: _queue_refund_review_email(
                    booking=locked_booking,
                    payment=paid_payment,
                    reason=paid_payment.review_reason,
                )
            )

    logger.info("Booking %s cancelled. Reason: %s", reference, reason)
    return locked_booking


def create_blocked_slot(
    *,
    studio: Studio,
    start_time,
    end_time,
    reason: str,
    created_by=None,
) -> BlockedSlot:
    """Create an administrative blocked slot for a studio.

    Raises ValidationError if the slot overlaps with existing confirmed/pending
    bookings or other blocked slots.
    """
    if start_time >= end_time:
        raise ValidationError({"end_time": "End time must be after start time."})

    with transaction.atomic():
        locked_studio = Studio.objects.select_for_update().get(id=studio.id)
        if not locked_studio.is_active:
            raise ValidationError({"studio": "This studio is no longer active."})

        overlapping_bookings = get_overlapping_bookings(
            studio=locked_studio, start_time=start_time, end_time=end_time
        )
        if overlapping_bookings.exists():
            raise ValidationError(
                {
                    "start_time": "Cannot block a time slot that has existing confirmed or pending bookings."
                }
            )

        overlapping_blocks = get_overlapping_blocks(
            studio=locked_studio, start_time=start_time, end_time=end_time
        )
        if overlapping_blocks.exists():
            raise ValidationError({"start_time": "This time slot is already blocked."})

        return BlockedSlot.objects.create(
            studio=locked_studio,
            start_time=start_time,
            end_time=end_time,
            reason=reason,
            created_by=created_by,
        )
