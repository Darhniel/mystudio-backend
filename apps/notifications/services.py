"""Services for queuing and processing emails.

Delivery uses the transactional-outbox pattern: business code only inserts a
row, and a worker sends it later. That keeps a provider outage from rolling
back (or 500-ing) a booking or payment that already succeeded.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from apps.notifications.models import EmailOutbox, EmailOutboxStatus
from apps.notifications.resend_client import ResendClientError, send_email

logger = logging.getLogger("mystudio.notifications")

MAX_RETRIES = 5
PROCESSING_TIMEOUT_MINUTES = 15
MAX_BACKOFF_MINUTES = 60


def _setting(name: str, default):
    return getattr(settings, name, default)


def queue_email_task(
    *,
    event_idempotency_key: str,
    recipient_email: str,
    notification_type: str,
    template_name: str,
    context: dict,
    booking_reference: str = "",
    payment_reference: str = "",
) -> None:
    """Queue an email for delivery and never break the caller.

    This is normally called from ``transaction.on_commit``, so an exception
    here would surface as a 500 *after* the booking/payment was already stored.
    Failures are logged and swallowed; the caller's business outcome is what
    matters, and the next event will still be queued.
    """
    try:
        if EmailOutbox.objects.filter(
            event_idempotency_key=event_idempotency_key
        ).exists():
            logger.info("Email already queued for event: %s", event_idempotency_key)
            return

        html_content = render_to_string(f"emails/{template_name}.html", context)
        text_content = render_to_string(f"emails/{template_name}.txt", context)

        EmailOutbox.objects.create(
            event_idempotency_key=event_idempotency_key,
            recipient_email=recipient_email,
            notification_type=notification_type,
            booking_reference=booking_reference,
            payment_reference=payment_reference,
            subject=context.get("subject", "MyStudio Notification"),
            html_content=html_content,
            text_content=text_content,
            status=EmailOutboxStatus.PENDING,
        )
    except IntegrityError:
        # Another worker queued the same event between the existence check and
        # the insert. That is the desired outcome.
        logger.info("Email already queued for event: %s", event_idempotency_key)
    except Exception:
        logger.exception(
            "Could not queue email for event %s; the business action was kept.",
            event_idempotency_key,
        )


def _recover_stuck_emails(now) -> int:
    """Return emails abandoned mid-send by a crashed worker to the retry pool."""
    timeout = _setting(
        "EMAIL_OUTBOX_PROCESSING_TIMEOUT_MINUTES", PROCESSING_TIMEOUT_MINUTES
    )
    cutoff = now - timedelta(minutes=timeout)

    recovered = EmailOutbox.objects.filter(
        status=EmailOutboxStatus.PROCESSING,
        last_attempt_at__lt=cutoff,
    ).update(status=EmailOutboxStatus.FAILED, next_attempt_at=now)

    if recovered:
        logger.warning("Recovered %s stuck email(s) from a dead worker.", recovered)
        EmailOutbox.objects.filter(
            status=EmailOutboxStatus.FAILED,
            attempt_count__gte=MAX_RETRIES,
        ).update(status=EmailOutboxStatus.DEAD)

    return recovered


def _retry_delay_minutes(attempt_count: int) -> int:
    """Exponential backoff capped so the queue cannot stall forever."""
    return min(2 ** max(attempt_count - 1, 0), MAX_BACKOFF_MINUTES)


def process_email_outbox_batch(batch_size: int = 50) -> int:
    """Send due emails, with stuck recovery, backoff, and dead-lettering.

    Uses ``select_for_update(skip_locked=True)`` so concurrent workers do not
    send the same row twice. Returns the number of emails sent successfully.
    """
    now = timezone.now()
    _recover_stuck_emails(now)

    with transaction.atomic():
        emails = list(
            EmailOutbox.objects.select_for_update(skip_locked=True)
            .filter(
                status__in=[EmailOutboxStatus.PENDING, EmailOutboxStatus.FAILED],
                attempt_count__lt=MAX_RETRIES,
            )
            .filter(
                Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now)
            )
            .order_by("created_at")[:batch_size]
        )

        for email in emails:
            email.attempt_count += 1
            email.last_attempt_at = now
            email.next_attempt_at = None
            email.status = EmailOutboxStatus.PROCESSING
            email.save(
                update_fields=[
                    "attempt_count",
                    "last_attempt_at",
                    "next_attempt_at",
                    "status",
                    "updated_at",
                ]
            )

    success_count = 0

    for email in emails:
        try:
            send_email(
                to=email.recipient_email,
                subject=email.subject,
                html=email.html_content,
                text=email.text_content,
            )
            email.status = EmailOutboxStatus.SENT
            email.sent_at = now
            email.error_message = ""
            success_count += 1
            logger.info("Email sent successfully: %s", email.event_idempotency_key)

        except ResendClientError as e:
            error_str = str(e)
            is_permanent = "Permanent failure" in error_str

            email.error_message = error_str[:500]
            if is_permanent:
                # Retrying a bad address or rejected payload cannot succeed.
                email.status = EmailOutboxStatus.DEAD
                logger.warning(
                    "Permanent email delivery failure (dead-lettered): %s",
                    email.event_idempotency_key,
                )
            else:
                email.status = EmailOutboxStatus.FAILED
                email.next_attempt_at = now + timedelta(
                    minutes=_retry_delay_minutes(email.attempt_count)
                )
                logger.error(
                    "Temporary email delivery failure (retry at %s): %s",
                    email.next_attempt_at,
                    email.event_idempotency_key,
                )

        except Exception as e:
            email.status = EmailOutboxStatus.FAILED
            email.error_message = f"Unexpected error: {str(e)[:500]}"
            email.next_attempt_at = now + timedelta(
                minutes=_retry_delay_minutes(email.attempt_count)
            )
            logger.exception(
                "Unexpected error processing email %s", email.event_idempotency_key
            )

        if (
            email.status == EmailOutboxStatus.FAILED
            and email.attempt_count >= MAX_RETRIES
        ):
            email.status = EmailOutboxStatus.DEAD
            email.next_attempt_at = None
            logger.error(
                "Email %s exhausted %s attempts; dead-lettered.",
                email.event_idempotency_key,
                MAX_RETRIES,
            )

        email.save(
            update_fields=[
                "status",
                "sent_at",
                "error_message",
                "next_attempt_at",
                "updated_at",
            ]
        )

    if success_count > 0:
        logger.info("Processed email outbox: %s sent successfully.", success_count)

    return success_count


def purge_email_outbox(*, older_than_days: int = 30) -> int:
    """Delete delivered and dead emails older than the retention window."""
    cutoff = timezone.now() - timedelta(days=older_than_days)
    deleted, _ = EmailOutbox.objects.filter(
        status__in=[EmailOutboxStatus.SENT, EmailOutboxStatus.DEAD],
        updated_at__lt=cutoff,
    ).delete()
    if deleted:
        logger.info("Purged %s old outbox email(s).", deleted)
    return deleted
