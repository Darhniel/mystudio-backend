"""Write-side business logic for payments."""

import hashlib
import json
import logging
import secrets
import uuid
from datetime import datetime, timedelta


from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.bookings.models import Booking, BookingStatus
from apps.bookings.selectors import (
    get_booked_equipment_quantities,
    get_overlapping_blocks,
    get_overlapping_bookings,
)
from apps.payments.models import (
    Payment,
    PaymentStatus,
    WebhookEvent,
    WebhookEventStatus,
)
from apps.payments import webhook_utils
from apps.payments import paystack_client
from apps.notifications.services import queue_email_task

logger = logging.getLogger("mystudio.payments")

#: A worker that crashes between creating an ``INITIALIZING`` payment and
#: calling Paystack would otherwise block every retry for that booking. After
#: this grace period the attempt is treated as abandoned and may be replaced.
INITIALIZING_GRACE_SECONDS = 120


def initialize_payment(*, booking_reference: str, access_token: str) -> dict:
    """Initialize a Paystack transaction for a pending booking.

    Security & Business Guarantees:
    1. Booking is authorized via high-entropy access token.
    2. Booking status is PENDING_PAYMENT and hold has not expired.
    3. No successful payment already exists for this booking.
    4. Existing valid INITIALIZED attempts are reused (prevents duplicate charges).
    5. Database transactions are NOT held open during external HTTP requests.
    6. The 10-minute booking hold is never extended.
    7. Payment amount is strictly copied from booking.total_amount_kobo.
    """
    now = timezone.now()

    # STEP 1: Validate and lock within a short transaction
    with transaction.atomic():
        booking = (
            Booking.objects.select_for_update()
            .filter(reference=booking_reference)
            .first()
        )

        if not booking:
            raise ValidationError({"booking": "Booking not found."})

        if not secrets.compare_digest(booking.access_token, access_token):
            raise ValidationError({"token": "Invalid or missing access token."})

        if booking.status == BookingStatus.EXPIRED:
            raise ValidationError(
                {"booking": "Booking has expired; payment cannot be initialized."}
            )

        if booking.status != BookingStatus.PENDING_PAYMENT:
            raise ValidationError({"booking": "Booking is not pending payment."})

        if booking.payment_hold_expires_at <= now:
            raise ValidationError({"booking": "Payment hold has expired."})

        if booking.payments.filter(status=PaymentStatus.SUCCESS).exists():
            raise ValidationError(
                {"booking": "Booking already has a successful payment."}
            )

        # STEP 2: Duplicate initialization protection
        # A very recent INITIALIZING row means another request is mid-flight.
        in_flight = (
            booking.payments.filter(status=PaymentStatus.INITIALIZING)
            .order_by("-created_at")
            .first()
        )
        if in_flight:
            age_seconds = (now - in_flight.created_at).total_seconds()
            if age_seconds < INITIALIZING_GRACE_SECONDS:
                raise ValidationError(
                    {
                        "payment": (
                            "A payment attempt is already being initialized. "
                            "Please try again shortly."
                        )
                    }
                )

            # The worker died before hearing back from Paystack; release the
            # booking so the guest can retry instead of being locked out until
            # the hold expires.
            in_flight.status = PaymentStatus.FAILED
            in_flight.gateway_response = {
                "error": "Initialization did not complete in time."
            }
            in_flight.save(
                update_fields=["status", "gateway_response", "updated_at"]
            )

        # Reuse the most recent initialized attempt if one is still valid.
        existing_payment = (
            booking.payments.filter(status=PaymentStatus.INITIALIZED)
            .order_by("-created_at")
            .first()
        )

        if existing_payment:
            return {
                "payment_reference": existing_payment.paystack_reference,
                "authorization_url": existing_payment.gateway_response.get(
                    "authorization_url"
                ),
                "access_code": existing_payment.gateway_response.get("access_code"),
                "booking_reference": booking.reference,
                "amount_kobo": existing_payment.amount_kobo,
                "currency": existing_payment.currency,
            }

        # STEP 3: Create new payment attempt record
        paystack_reference = f"PY-{booking.reference}-{uuid.uuid4().hex[:8]}"

        payment = Payment.objects.create(
            booking=booking,
            paystack_reference=paystack_reference,
            amount_kobo=booking.total_amount_kobo,  # Never trust frontend amount
            currency="NGN",
            status=PaymentStatus.INITIALIZING,
        )

    # STEP 4: HTTP request OUTSIDE the transaction to prevent holding DB locks
    try:
        paystack_data = paystack_client.initialize_transaction(
            amount_kobo=payment.amount_kobo,
            email=booking.customer_email,
            reference=paystack_reference,
            callback_url=settings.PAYSTACK_CALLBACK_URL,
        )
    except paystack_client.PaystackAPIError as e:
        # Handle initialization failure without corrupting the booking
        with transaction.atomic():
            payment_refreshed = Payment.objects.select_for_update().get(id=payment.id)
            payment_refreshed.status = PaymentStatus.FAILED
            payment_refreshed.gateway_response = {"error": str(e)}
            payment_refreshed.save(
                update_fields=["status", "gateway_response", "updated_at"]
            )

        logger.error(f"Paystack initialization failed for {paystack_reference}: {e}")
        raise ValidationError(
            {"payment": "Failed to initialize payment with Paystack."}
        )

    # STEP 5: Update payment to INITIALIZED
    with transaction.atomic():
        payment_refreshed = Payment.objects.select_for_update().get(id=payment.id)
        payment_refreshed.status = PaymentStatus.INITIALIZED
        payment_refreshed.initialized_at = timezone.now()
        payment_refreshed.gateway_response = {
            "authorization_url": paystack_data.get("authorization_url"),
            "access_code": paystack_data.get("access_code"),
            "reference": paystack_data.get("reference"),
        }
        payment_refreshed.save(
            update_fields=["status", "initialized_at", "gateway_response", "updated_at"]
        )

    return {
        "payment_reference": payment_refreshed.paystack_reference,
        "authorization_url": payment_refreshed.gateway_response["authorization_url"],
        "access_code": payment_refreshed.gateway_response["access_code"],
        "booking_reference": booking.reference,
        "amount_kobo": payment_refreshed.amount_kobo,
        "currency": payment_refreshed.currency,
    }


# Mapping of Paystack API statuses to our internal PaymentStatus
PAYSTACK_STATUS_MAP = {
    "success": PaymentStatus.SUCCESS,
    "failed": PaymentStatus.FAILED,
    "abandoned": PaymentStatus.ABANDONED,
    "pending": PaymentStatus.PENDING,
    "ongoing": PaymentStatus.ONGOING,
    "processing": PaymentStatus.PROCESSING,
    "reversed": PaymentStatus.REVERSED,
}


def _parse_paid_at(raw_value, fallback):
    """Parse Paystack's ISO timestamp into an aware datetime."""
    if not raw_value:
        return None

    parsed = parse_datetime(raw_value)
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(str(raw_value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return fallback

    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _sanitize_gateway_response(verified_data: dict) -> dict:
    """Keep only the fields support staff need, never the full auth payload."""
    authorization = verified_data.get("authorization") or {}
    if not isinstance(authorization, dict):
        authorization = {}

    safe_authorization = {
        key: authorization[key]
        for key in ("card_type", "last4", "bank", "exp_month", "exp_year")
        if authorization.get(key) is not None
    }

    return {
        "status": verified_data.get("status"),
        "message": verified_data.get("message"),
        "gateway_response": verified_data.get("gateway_response"),
        "channel": verified_data.get("channel"),
        "authorization": safe_authorization,
    }


def _queue_review_email(*, payment: Payment) -> None:
    booking = payment.booking
    ops_email = getattr(
        settings, "MYSTUDIO_OPERATIONS_EMAIL", "operations@mystudio.ng"
    )
    booking_reference = booking.reference
    payment_reference = payment.paystack_reference
    reason = payment.review_reason or "Manual review required."
    customer_name = booking.customer_full_name
    customer_email = booking.customer_email
    amount = f"{payment.amount_kobo / 100:,.2f}"
    payment_id = payment.pk

    transaction.on_commit(
        lambda: queue_email_task(
            event_idempotency_key=f"admin_review_{booking_reference}_{payment_id}",
            recipient_email=ops_email,
            notification_type="admin_requires_review",
            booking_reference=booking_reference,
            payment_reference=payment_reference,
            template_name="requires_review_admin",
            context={
                "subject": f"ACTION REQUIRED: Payment Review for {booking_reference}",
                "booking_reference": booking_reference,
                "customer_name": customer_name,
                "customer_email": customer_email,
                "total_amount_naira": amount,
                "review_reason": reason,
            },
        )
    )


def verify_and_process_payment(*, reference: str, access_token: str) -> dict:
    """Securely verify a Paystack transaction and confirm the booking if eligible.

    This is the single source of truth for payment verification. It can be
    triggered by the frontend callback or a webhook. It strictly validates
    the provider response and uses row-level locking to prevent race conditions.

    A successful charge whose amount or currency does not match what we
    requested is never marked FAILED: the customer's money moved, so the
    payment is parked in REQUIRES_REVIEW for a human to refund or reconcile.
    """
    now = timezone.now()

    # STEP 1: Find payment and validate access token (outside transaction for speed)
    try:
        payment = Payment.objects.select_related("booking").get(
            paystack_reference=reference
        )
    except Payment.DoesNotExist:
        raise ValidationError({"reference": "Invalid or unknown payment reference."})

    if not secrets.compare_digest(payment.booking.access_token, access_token):
        raise ValidationError({"token": "Invalid or missing access token."})

    # STEP 2: Call Paystack API to verify (NEVER trust frontend claims)
    try:
        verified_data = paystack_client.verify_transaction(reference=reference)
    except paystack_client.PaystackAPIError as e:
        logger.error("Paystack verification failed for %s: %s", reference, e)
        raise ValidationError({"payment": f"Verification failed: {e}"})

    # STEP 3: Validate provider response shape
    ps_reference = verified_data.get("reference")
    ps_amount = verified_data.get("amount", 0)
    ps_currency = (verified_data.get("currency") or "").upper()
    ps_status = (verified_data.get("status") or "").lower()
    ps_transaction_id = verified_data.get("id")
    ps_channel = verified_data.get("channel", "")
    ps_paid_at_raw = verified_data.get("paid_at")

    if ps_reference != reference:
        raise ValidationError({"reference": "Reference mismatch in provider response."})

    target_status = PAYSTACK_STATUS_MAP.get(ps_status)
    if not target_status:
        raise ValidationError({"status": f"Unhandled Paystack status: {ps_status}"})

    paid_at = _parse_paid_at(ps_paid_at_raw, now)

    # STEP 4: Database transaction with row-level locking
    with transaction.atomic():
        # Lock booking before payment, matching the cancellation service order.
        locked_booking = (
            Booking.objects.select_for_update().filter(id=payment.booking_id).first()
        )
        locked_payment = (
            Payment.objects.select_for_update().filter(id=payment.id).first()
        )

        if not locked_payment or not locked_booking:
            raise ValidationError({"system": "Booking or payment record not found."})

        # IDEMPOTENCY: do not overwrite an already-resolved payment.
        if locked_payment.status in (
            PaymentStatus.SUCCESS,
            PaymentStatus.REQUIRES_REVIEW,
            PaymentStatus.REFUND_PENDING,
            PaymentStatus.REFUNDED,
        ):
            logger.info(
                "Payment %s already resolved as %s. Idempotent return.",
                reference,
                locked_payment.status,
            )
            return {
                "status": locked_payment.status,
                "booking_status": locked_booking.status,
                "message": "Payment already processed.",
            }

        # STEP 5: Persist verified metadata before deciding the outcome.
        locked_payment.paystack_transaction_id = (
            str(ps_transaction_id)
            if ps_transaction_id
            else locked_payment.paystack_transaction_id
        )
        locked_payment.payment_channel = ps_channel or locked_payment.payment_channel
        locked_payment.verified_at = now
        locked_payment.gateway_response = _sanitize_gateway_response(verified_data)

        # A charged payment with the wrong amount/currency is a money
        # integrity problem, not a failed payment.
        if target_status == PaymentStatus.SUCCESS and (
            ps_amount != locked_payment.amount_kobo or ps_currency != "NGN"
        ):
            reason = (
                f"Amount/currency mismatch: expected "
                f"{locked_payment.amount_kobo} NGN, got {ps_amount} "
                f"{ps_currency or 'unknown'}."
            )
            locked_payment.status = PaymentStatus.REQUIRES_REVIEW
            locked_payment.review_reason = reason[:255]
            if paid_at is not None:
                locked_payment.paid_at = paid_at
            locked_payment.save(
                update_fields=[
                    "status",
                    "review_reason",
                    "paystack_transaction_id",
                    "payment_channel",
                    "paid_at",
                    "verified_at",
                    "gateway_response",
                    "updated_at",
                ]
            )
            _queue_review_email(payment=locked_payment)
            logger.error(
                "Payment %s succeeded with mismatched terms; flagged for review: %s",
                reference,
                reason,
            )
            return {
                "status": locked_payment.status,
                "booking_status": locked_booking.status,
                "message": reason,
                "requires_review": True,
            }

        if target_status == PaymentStatus.SUCCESS:
            can_fulfill = False

            # Check if booking is still valid (PENDING_PAYMENT or EXPIRED but slot is free)
            if locked_booking.status in (
                BookingStatus.PENDING_PAYMENT,
                BookingStatus.EXPIRED,
            ):
                overlapping_bookings = get_overlapping_bookings(
                    studio=locked_booking.studio,
                    start_time=locked_booking.start_time,
                    end_time=locked_booking.end_time,
                    exclude_booking_id=locked_booking.id,
                )
                overlapping_blocks = get_overlapping_blocks(
                    studio=locked_booking.studio,
                    start_time=locked_booking.start_time,
                    end_time=locked_booking.end_time,
                )

                equipment_available = True
                for be in locked_booking.equipment_items.all():
                    booked_qty = get_booked_equipment_quantities(
                        equipment_ids=[str(be.equipment_id)],
                        start_time=locked_booking.start_time,
                        end_time=locked_booking.end_time,
                        exclude_booking_id=locked_booking.id,
                    ).get(str(be.equipment_id), 0)

                    if booked_qty + be.quantity > be.equipment.stock_quantity:
                        equipment_available = False
                        break

                if (
                    not overlapping_bookings.exists()
                    and not overlapping_blocks.exists()
                    and equipment_available
                ):
                    can_fulfill = True

            if can_fulfill:
                # Auto-confirm (whether within hold period or late but still available)
                locked_booking.status = BookingStatus.CONFIRMED
                locked_booking.save(update_fields=["status", "updated_at"])
                locked_payment.status = PaymentStatus.SUCCESS
                logger.info(
                    "Booking %s confirmed via verified payment %s",
                    locked_booking.reference,
                    reference,
                )

                b_ref = locked_booking.reference
                c_email = locked_booking.customer_email
                c_name = locked_booking.customer_full_name
                s_name = locked_booking.studio.name
                s_time = locked_booking.start_time.strftime("%Y-%m-%d %H:%M")
                e_time = locked_booking.end_time.strftime("%Y-%m-%d %H:%M")
                amt = f"{locked_payment.amount_kobo / 100:,.2f}"
                chan = locked_payment.payment_channel or "Card"
                p_ref = locked_payment.paystack_reference
                ops_email = getattr(
                    settings, "MYSTUDIO_OPERATIONS_EMAIL", "operations@mystudio.ng"
                )

                # Queue emails AFTER transaction commits
                transaction.on_commit(
                    lambda: queue_email_task(
                        event_idempotency_key=f"confirm_{b_ref}_{p_ref}",
                        recipient_email=c_email,
                        notification_type="booking_confirmed_and_receipt",
                        booking_reference=b_ref,
                        payment_reference=p_ref,
                        template_name="confirmed_and_receipt",
                        context={
                            "subject": f"Booking Confirmed & Payment Receipt: {b_ref}",
                            "customer_name": c_name,
                            "booking_reference": b_ref,
                            "studio_name": s_name,
                            "start_time": s_time,
                            "end_time": e_time,
                            "total_amount_naira": amt,
                            "payment_channel": chan,
                        },
                    )
                )

                transaction.on_commit(
                    lambda: queue_email_task(
                        event_idempotency_key=f"admin_confirm_{b_ref}_{p_ref}",
                        recipient_email=ops_email,
                        notification_type="admin_new_confirmed_booking",
                        booking_reference=b_ref,
                        payment_reference=p_ref,
                        template_name="new_confirmed_booking_admin",
                        context={
                            "subject": f"New Confirmed Booking: {b_ref}",
                            "booking_reference": b_ref,
                            "customer_name": c_name,
                            "customer_email": c_email,
                            "studio_name": s_name,
                            "start_time": s_time,
                            "end_time": e_time,
                            "total_amount_naira": amt,
                        },
                    )
                )
            else:
                # Late payment where slot is taken: flag for manual review
                locked_payment.status = PaymentStatus.REQUIRES_REVIEW
                locked_payment.review_reason = (
                    "Late payment: requested slot is no longer available."
                )
                _queue_review_email(payment=locked_payment)

                logger.warning(
                    "Payment %s succeeded, but booking %s slot is no longer "
                    "available. Flagged for review.",
                    reference,
                    locked_booking.reference,
                )

        elif target_status in (
            PaymentStatus.PENDING,
            PaymentStatus.ONGOING,
            PaymentStatus.PROCESSING,
        ):
            # Transient states: update status but do NOT mark as failed
            locked_payment.status = target_status
            logger.info(
                "Payment %s is %s. Awaiting final status.", reference, target_status
            )

        elif target_status in (
            PaymentStatus.FAILED,
            PaymentStatus.ABANDONED,
            PaymentStatus.REVERSED,
        ):
            # Terminal failure states
            locked_payment.status = target_status
            logger.info("Payment %s resolved as %s.", reference, target_status)

        # STEP 6: Persist the outcome.
        if target_status == PaymentStatus.SUCCESS and paid_at is not None:
            locked_payment.paid_at = paid_at

        locked_payment.save(
            update_fields=[
                "status",
                "paystack_transaction_id",
                "payment_channel",
                "paid_at",
                "verified_at",
                "gateway_response",
                "review_reason",
                "updated_at",
            ]
        )

        return {
            "status": locked_payment.status,
            "booking_status": locked_booking.status,
            "payment_reference": locked_payment.paystack_reference,
        }


def refund_payment(*, payment: Payment, reason: str = "", requested_by=None) -> Payment:
    """Refund a charged payment through Paystack and record the outcome.

    Only payments that actually moved money (SUCCESS or REQUIRES_REVIEW) can
    be refunded. The row moves through REFUND_PENDING while the gateway call is
    in flight so a concurrent admin cannot request the same refund twice.
    """
    now = timezone.now()

    with transaction.atomic():
        locked_payment = (
            Payment.objects.select_for_update()
            .filter(id=payment.id)
            .first()
        )
        if locked_payment is None:
            raise ValidationError({"payment": "Payment not found."})

        if locked_payment.status == PaymentStatus.REFUNDED:
            raise ValidationError({"payment": "This payment was already refunded."})
        if locked_payment.status == PaymentStatus.REFUND_PENDING:
            raise ValidationError(
                {"payment": "A refund is already pending for this payment."}
            )
        if locked_payment.status not in (
            PaymentStatus.SUCCESS,
            PaymentStatus.REQUIRES_REVIEW,
        ):
            raise ValidationError(
                {"payment": "Only successful or under-review payments can be refunded."}
            )

        previous_status = locked_payment.status
        locked_payment.status = PaymentStatus.REFUND_PENDING
        locked_payment.refund_reason = reason[:255]
        locked_payment.save(
            update_fields=["status", "refund_reason", "updated_at"]
        )

        payment_id = locked_payment.id
        paystack_reference = locked_payment.paystack_reference
        amount_kobo = locked_payment.amount_kobo
        booking_reference = locked_payment.booking.reference

    try:
        result = paystack_client.refund_transaction(
            reference=paystack_reference, amount_kobo=amount_kobo
        )
    except paystack_client.PaystackAPIError as e:
        with transaction.atomic():
            failed_payment = Payment.objects.select_for_update().get(id=payment_id)
            failed_payment.status = previous_status
            failed_payment.save(update_fields=["status", "updated_at"])
        logger.error("Refund failed for payment %s: %s", paystack_reference, e)
        raise ValidationError(
            {"payment": "Refund could not be processed with Paystack."}
        )

    with transaction.atomic():
        refunded_payment = (
            Payment.objects.select_for_update()
            .select_related("booking")
            .get(id=payment_id)
        )
        refunded_payment.status = PaymentStatus.REFUNDED
        refunded_payment.refunded_at = timezone.now()
        refunded_payment.review_reason = ""
        refunded_payment.refund_reference = str(
            (result or {}).get("reference")
            or (result or {}).get("id")
            or (result or {}).get("transaction")
            or ""
        )[:100]
        refunded_payment.save(
            update_fields=[
                "status",
                "refunded_at",
                "refund_reference",
                "refund_reason",
                "review_reason",
                "updated_at",
            ]
        )

    logger.info(
        "Payment %s for booking %s refunded by %s. Reason: %s",
        paystack_reference,
        booking_reference,
        requested_by,
        reason or "not supplied",
    )
    return refunded_payment


def reconcile_stale_payments(
    *, older_than_minutes: int = 30, limit: int = 100
) -> dict:
    """Re-verify payments that never reached a terminal state.

    Payment attempts can be stranded when the browser closes, the callback is
    lost, or a webhook is never delivered. This sweep asks Paystack for the
    authoritative status and lets the normal verification path update the
    booking. It never mutates a resolved payment.
    """
    cutoff = timezone.now() - timedelta(minutes=older_than_minutes)
    stale = list(
        Payment.objects.select_related("booking")
        .filter(
            status__in=[
                PaymentStatus.INITIALIZING,
                PaymentStatus.INITIALIZED,
                PaymentStatus.PENDING,
                PaymentStatus.ONGOING,
                PaymentStatus.PROCESSING,
            ],
            created_at__lte=cutoff,
        )
        .order_by("created_at")[:limit]
    )

    checked = 0
    resolved = 0
    failed = 0

    for payment in stale:
        checked += 1
        try:
            verify_and_process_payment(
                reference=payment.paystack_reference,
                access_token=payment.booking.access_token,
            )
            resolved += 1
        except ValidationError as e:
            failed += 1
            logger.warning(
                "Reconciliation could not resolve payment %s: %s",
                payment.paystack_reference,
                e,
            )
        except Exception:
            failed += 1
            logger.exception(
                "Reconciliation crashed for payment %s",
                payment.paystack_reference,
            )

    if checked:
        logger.info(
            "Reconciled %s stale payments (%s resolved, %s failed).",
            checked,
            resolved,
            failed,
        )

    return {"checked": checked, "resolved": resolved, "failed": failed}


def process_paystack_webhook(
    *, raw_body: bytes, signature_header: str, legacy_signature_header: str = None
) -> dict:
    """
    Process a Paystack webhook event securely and idempotently.

    Returns a dict for the HTTP response. Raises ValueError for temporary
    failures (triggering a 500 response so Paystack retries).
    """
    # 1. Validate signature
    if signature_header:
        webhook_utils.verify_current_signature(raw_body, signature_header)
    elif legacy_signature_header:
        webhook_utils.verify_legacy_signature(raw_body, legacy_signature_header)
    else:
        raise webhook_utils.WebhookSignatureError(
            "No valid signature header provided"
        )

    # 2. Parse payload
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except json.JSONDecodeError:
        raise ValueError("Invalid JSON payload")

    event_type = payload.get("event")
    event_data = payload.get("data", {})
    reference = event_data.get("reference")

    # 3. Create or get WebhookEvent record for idempotency
    fingerprint = hashlib.sha256(raw_body).hexdigest()

    with transaction.atomic():
        webhook_event, created = WebhookEvent.objects.select_for_update().get_or_create(
            event_fingerprint=fingerprint,
            defaults={
                "event_type": event_type,
                "transaction_reference": reference,
                "status": WebhookEventStatus.PENDING,
                "raw_payload": {
                    "event": event_type,
                    "reference": reference,
                    "status": event_data.get("status"),
                },
            },
        )

        if not created:
            if webhook_event.status == WebhookEventStatus.SUCCESS:
                logger.info(f"Duplicate webhook event already processed: {fingerprint}")
                return {"status": "success", "message": "Event already processed"}
            elif webhook_event.status == WebhookEventStatus.FAILED:
                logger.warning(
                    f"Retrying previously failed webhook event: {fingerprint}"
                )
                webhook_event.status = WebhookEventStatus.PENDING
                webhook_event.save(update_fields=["status"])

    # A successful duplicate can return after the transaction releases its lock.
    if not created and webhook_event.status == WebhookEventStatus.SUCCESS:
        logger.info(f"Duplicate webhook event already processed: {fingerprint}")
        return {"status": "success", "message": "Event already processed"}

    def finish_event(*, status_value, error_message=""):
        with transaction.atomic():
            event = WebhookEvent.objects.select_for_update().get(pk=webhook_event.pk)
            event.status = status_value
            event.error_message = error_message
            event.processed_at = timezone.now()
            event.save(update_fields=["status", "error_message", "processed_at"])

    if event_type != "charge.success":
        finish_event(status_value=WebhookEventStatus.SUCCESS)
        return {
            "status": "ignored",
            "message": f"Event type {event_type} not handled",
        }

    if not reference:
        finish_event(
            status_value=WebhookEventStatus.FAILED,
            error_message="Missing transaction reference",
        )
        return {"status": "failed", "message": "Missing reference"}

    try:
        payment = Payment.objects.select_related("booking").get(
            paystack_reference=reference
        )
    except Payment.DoesNotExist:
        finish_event(
            status_value=WebhookEventStatus.FAILED,
            error_message="Unknown payment reference",
        )
        return {"status": "failed", "message": "Unknown reference"}

    if payment.status in (
        PaymentStatus.SUCCESS,
        PaymentStatus.REQUIRES_REVIEW,
        PaymentStatus.REFUND_PENDING,
        PaymentStatus.REFUNDED,
    ):
        finish_event(status_value=WebhookEventStatus.SUCCESS)
        return {
            "status": payment.status,
            "booking_status": payment.booking.status,
            "message": "Payment already processed.",
        }

    try:
        # A valid signature authenticates the webhook; the token is passed to
        # the shared verification service for its defense-in-depth check.
        result = verify_and_process_payment(
            reference=reference,
            access_token=payment.booking.access_token,
        )
    except ValidationError as e:
        finish_event(
            status_value=WebhookEventStatus.FAILED,
            error_message=str(e)[:500],
        )
        validation_fields = getattr(e, "message_dict", {})
        if any(
            field in validation_fields for field in ("amount", "currency", "reference")
        ):
            # The customer may already have been charged. Never bury a money
            # discrepancy as FAILED; park it for a human decision.
            with transaction.atomic():
                locked_payment = Payment.objects.select_for_update().get(pk=payment.pk)
                if locked_payment.status not in (
                    PaymentStatus.SUCCESS,
                    PaymentStatus.REQUIRES_REVIEW,
                    PaymentStatus.REFUND_PENDING,
                    PaymentStatus.REFUNDED,
                ):
                    locked_payment.status = PaymentStatus.REQUIRES_REVIEW
                    locked_payment.review_reason = str(e)[:255]
                    locked_payment.gateway_response = {
                        "error": "amount_currency_mismatch"
                    }
                    locked_payment.save(
                        update_fields=[
                            "status",
                            "review_reason",
                            "gateway_response",
                            "updated_at",
                        ]
                    )
        return {"status": "failed", "message": "Validation failed"}
    except Exception as e:
        finish_event(
            status_value=WebhookEventStatus.FAILED,
            error_message="Temporary processing error",
        )
        logger.error(f"Webhook temporary processing failed for {reference}: {e}")
        raise ValueError(f"Processing failed: {e}") from e

    finish_event(status_value=WebhookEventStatus.SUCCESS)
    return result
