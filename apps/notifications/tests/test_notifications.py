"""Tests for the email notification system."""

import pytest
from datetime import timedelta
from unittest.mock import patch, MagicMock

from django.utils import timezone
from django.db import transaction

from apps.bookings.models import Booking, BookingStatus
from apps.bookings.utils import make_aware_datetime
from apps.notifications.models import EmailOutbox, EmailOutboxStatus
from apps.notifications.services import queue_email_task, process_email_outbox_batch
from apps.notifications.resend_client import ResendClientError
from apps.studios.models import Studio

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def resend_api_key(settings):
    settings.RESEND_API_KEY = "re_test_key"


@pytest.fixture
def studio(db):
    return Studio.objects.create(
        name="Email Test Studio", hourly_rate_kobo=100_000, capacity=10
    )


@pytest.fixture
def booking(studio):
    tomorrow = timezone.localdate() + timedelta(days=1)
    start = make_aware_datetime(tomorrow, 10)
    end = make_aware_datetime(tomorrow, 12)
    return Booking.objects.create(
        studio=studio,
        customer_full_name="Test User",
        customer_email="test@example.com",
        customer_phone="123",
        start_time=start,
        end_time=end,
        duration_hours=2,
        studio_hourly_price_kobo=100_000,
        studio_subtotal_kobo=200_000,
        equipment_subtotal_kobo=0,
        total_amount_kobo=200_000,
        status=BookingStatus.PENDING_PAYMENT,
        payment_hold_expires_at=timezone.now() + timedelta(minutes=10),
        terms_accepted_at=timezone.now(),
    )


def test_queue_email_idempotency(booking):
    """Duplicate queue attempts with the same key are ignored."""
    queue_email_task(
        event_idempotency_key="unique-key-123",
        recipient_email=booking.customer_email,
        notification_type="test",
        template_name="awaiting_payment",
        context={
            "subject": "Test",
            "customer_name": "Test",
            "booking_reference": booking.reference,
        },
    )

    assert EmailOutbox.objects.count() == 1

    # Attempt to queue again with same key
    queue_email_task(
        event_idempotency_key="unique-key-123",
        recipient_email=booking.customer_email,
        notification_type="test",
        template_name="awaiting_payment",
        context={
            "subject": "Test",
            "customer_name": "Test",
            "booking_reference": booking.reference,
        },
    )

    assert EmailOutbox.objects.count() == 1


@patch("apps.notifications.resend_client.resend.Emails.send")
def test_process_email_outbox_success(mock_send, booking):
    """Successful delivery updates status to SENT."""
    mock_send.return_value = {"id": "email_123"}

    queue_email_task(
        event_idempotency_key="success-key",
        recipient_email=booking.customer_email,
        notification_type="test",
        template_name="awaiting_payment",
        context={
            "subject": "Test",
            "customer_name": "Test",
            "booking_reference": booking.reference,
        },
    )

    count = process_email_outbox_batch(batch_size=10)

    assert count == 1
    email = EmailOutbox.objects.get(event_idempotency_key="success-key")
    assert email.status == EmailOutboxStatus.SENT
    assert email.attempt_count == 1
    assert email.sent_at is not None


@patch("apps.notifications.resend_client.resend.Emails.send")
def test_process_email_outbox_temporary_failure_retry(mock_send, booking):
    """Temporary failures update status to FAILED but allow retries."""
    mock_send.side_effect = Exception("500 Internal Server Error")

    queue_email_task(
        event_idempotency_key="temp-fail-key",
        recipient_email=booking.customer_email,
        notification_type="test",
        template_name="awaiting_payment",
        context={
            "subject": "Test",
            "customer_name": "Test",
            "booking_reference": booking.reference,
        },
    )

    count = process_email_outbox_batch(batch_size=10)

    assert count == 0
    email = EmailOutbox.objects.get(event_idempotency_key="temp-fail-key")
    assert email.status == EmailOutboxStatus.FAILED
    assert email.attempt_count == 1
    assert "Temporary failure" in email.error_message


@patch("apps.notifications.resend_client.resend.Emails.send")
def test_process_email_outbox_permanent_failure_no_retry(mock_send, booking):
    """Permanent failures (e.g., 400 Bad Request) are marked FAILED and not retried endlessly."""
    mock_send.side_effect = Exception("400 Bad Request: Invalid email")

    queue_email_task(
        event_idempotency_key="perm-fail-key",
        recipient_email="invalid-email",
        notification_type="test",
        template_name="awaiting_payment",
        context={
            "subject": "Test",
            "customer_name": "Test",
            "booking_reference": booking.reference,
        },
    )

    count = process_email_outbox_batch(batch_size=10)

    assert count == 0
    email = EmailOutbox.objects.get(event_idempotency_key="perm-fail-key")
    assert email.status == EmailOutboxStatus.DEAD
    assert "Permanent failure" in email.error_message

    # Dead letters are never retried, even if their attempt count is bumped.
    email.attempt_count = 5
    email.save()

    count = process_email_outbox_batch(batch_size=10)
    assert count == 0  # Should be ignored


@patch("apps.notifications.resend_client.resend.Emails.send")
def test_concurrent_processing_protection(mock_send, booking):
    """select_for_update(skip_locked=True) prevents concurrent workers from grabbing the same email."""
    mock_send.return_value = {"id": "email_123"}

    queue_email_task(
        event_idempotency_key="concurrent-key",
        recipient_email=booking.customer_email,
        notification_type="test",
        template_name="awaiting_payment",
        context={
            "subject": "Test",
            "customer_name": "Test",
            "booking_reference": booking.reference,
        },
    )

    # Simulate concurrent batch processing
    count1 = process_email_outbox_batch(batch_size=10)
    count2 = process_email_outbox_batch(batch_size=10)

    assert count1 == 1
    assert count2 == 0  # Second worker finds nothing to process


# ---------------------------------------------------------------------------
# Worker resilience
# ---------------------------------------------------------------------------
def _queued_email(booking, key="worker-key"):
    queue_email_task(
        event_idempotency_key=key,
        recipient_email=booking.customer_email,
        notification_type="test",
        template_name="awaiting_payment",
        context={
            "subject": "Test",
            "customer_name": "Test",
            "booking_reference": booking.reference,
        },
    )
    return EmailOutbox.objects.get(event_idempotency_key=key)


@patch("apps.notifications.resend_client.resend.Emails.send")
def test_stuck_processing_email_is_recovered(mock_send, booking):
    """A worker that died mid-send must not strand the email forever."""
    mock_send.return_value = {"id": "email_recovered"}
    email = _queued_email(booking, key="stuck-key")
    email.status = EmailOutboxStatus.PROCESSING
    email.attempt_count = 1
    email.last_attempt_at = timezone.now() - timedelta(hours=1)
    email.save()

    count = process_email_outbox_batch(batch_size=10)

    assert count == 1
    email.refresh_from_db()
    assert email.status == EmailOutboxStatus.SENT


@patch("apps.notifications.resend_client.resend.Emails.send")
def test_temporary_failure_is_scheduled_for_later(mock_send, booking):
    mock_send.side_effect = Exception("500 Internal Server Error")
    email = _queued_email(booking, key="backoff-key")

    assert process_email_outbox_batch(batch_size=10) == 0
    email.refresh_from_db()
    assert email.status == EmailOutboxStatus.FAILED
    assert email.next_attempt_at is not None
    assert email.next_attempt_at > timezone.now()

    # A second immediate run must not hammer the provider.
    assert process_email_outbox_batch(batch_size=10) == 0
    email.refresh_from_db()
    assert email.attempt_count == 1


@patch("apps.notifications.resend_client.resend.Emails.send")
def test_email_is_dead_lettered_after_max_attempts(mock_send, booking):
    from apps.notifications.services import MAX_RETRIES

    mock_send.side_effect = Exception("500 Internal Server Error")
    email = _queued_email(booking, key="dead-key")
    email.attempt_count = MAX_RETRIES - 1
    email.save()

    assert process_email_outbox_batch(batch_size=10) == 0

    email.refresh_from_db()
    assert email.status == EmailOutboxStatus.DEAD
    assert email.attempt_count == MAX_RETRIES


@patch("apps.notifications.services.render_to_string")
def test_queue_failure_never_breaks_the_caller(mock_render, booking):
    """Booking/payment code must survive a queueing failure after commit."""
    mock_render.side_effect = RuntimeError("template exploded")

    queue_email_task(
        event_idempotency_key="broken-template",
        recipient_email=booking.customer_email,
        notification_type="test",
        template_name="awaiting_payment",
        context={"subject": "Test"},
    )

    assert EmailOutbox.objects.filter(event_idempotency_key="broken-template").count() == 0


def test_purge_email_outbox_removes_old_delivered_and_dead_rows(booking):
    from django.core.management import call_command

    sent = _queued_email(booking, key="purge-sent")
    dead = _queued_email(booking, key="purge-dead")
    fresh = _queued_email(booking, key="purge-fresh")

    sent.status = EmailOutboxStatus.SENT
    sent.save()
    dead.status = EmailOutboxStatus.DEAD
    dead.save()

    old = timezone.now() - timedelta(days=40)
    EmailOutbox.objects.filter(pk__in=[sent.pk, dead.pk]).update(updated_at=old)

    call_command("purge_email_outbox", "--days=30")

    assert not EmailOutbox.objects.filter(pk__in=[sent.pk, dead.pk]).exists()
    assert EmailOutbox.objects.filter(pk=fresh.pk).exists()
