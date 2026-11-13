"""Services for queuing and processing emails."""

import logging
from django.conf import settings
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from apps.notifications.models import EmailOutbox, EmailOutboxStatus
from apps.notifications.resend_client import send_email, ResendClientError

logger = logging.getLogger("mystudio.notifications")

MAX_RETRIES = 5


def queue_email_task(
    *,
    event_idempotency_key: str,
    recipient_email: str,
    notification_type: str,
    booking_reference: str = "",
    payment_reference: str = "",
    template_name: str,
    context: dict,
) -> None:
    """
    Queues an email for delivery.
    Designed to be called via transaction.on_commit() to ensure it does not
    block or roll back the primary business transaction.
    """
    if EmailOutbox.objects.filter(event_idempotency_key=event_idempotency_key).exists():
        logger.info(f"Email already queued for event: {event_idempotency_key}")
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


def process_email_outbox_batch(batch_size: int = 50) -> int:
    """
    Processes pending or failed emails.
    Uses select_for_update(skip_locked=True) to prevent concurrent workers
    from processing the same email simultaneously.
    """
    now = timezone.now()

    with transaction.atomic():
        emails = list(
            EmailOutbox.objects.select_for_update(skip_locked=True)
            .filter(
                status__in=[EmailOutboxStatus.PENDING, EmailOutboxStatus.FAILED],
                attempt_count__lt=MAX_RETRIES,
            )
            .order_by("created_at")[:batch_size]
        )

        for email in emails:
            email.attempt_count += 1
            email.last_attempt_at = now
            email.status = EmailOutboxStatus.PROCESSING
            email.save(
                update_fields=[
                    "attempt_count",
                    "last_attempt_at",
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
            logger.info(f"Email sent successfully: {email.event_idempotency_key}")

        except ResendClientError as e:
            error_str = str(e)
            is_permanent = "Permanent failure" in error_str

            email.status = EmailOutboxStatus.FAILED
            email.error_message = error_str[:500]

            if is_permanent:
                logger.warning(
                    f"Permanent email delivery failure: {email.event_idempotency_key}"
                )
            else:
                logger.error(
                    f"Temporary email delivery failure (will retry): {email.event_idempotency_key}"
                )

        except Exception as e:
            email.status = EmailOutboxStatus.FAILED
            email.error_message = f"Unexpected error: {str(e)[:500]}"
            logger.exception(
                f"Unexpected error processing email {email.event_idempotency_key}"
            )

        email.save(update_fields=["status", "sent_at", "error_message", "updated_at"])

    if success_count > 0:
        logger.info(f"Processed email outbox: {success_count} sent successfully.")

    return success_count
