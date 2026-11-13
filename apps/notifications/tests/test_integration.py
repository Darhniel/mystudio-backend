"""Integration tests for email notifications triggered by business events."""

import pytest
from datetime import timedelta
from unittest.mock import patch, MagicMock

from django.utils import timezone
from django.core.exceptions import ValidationError

from apps.bookings.models import Booking, BookingStatus
from apps.bookings.services import create_booking, cancel_booking, expire_pending_bookings_batch
from apps.bookings.utils import make_aware_datetime
from apps.payments.models import Payment, PaymentStatus
from apps.payments.services import verify_and_process_payment
from apps.notifications.models import EmailOutbox, EmailOutboxStatus
from apps.studios.models import Studio
from apps.equipment.models import Equipment

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def studio(db):
    return Studio.objects.create(name="Integration Studio", hourly_rate_kobo=100_000, capacity=10)

@pytest.fixture
def equipment(db):
    return Equipment.objects.create(name="Test Light", fixed_price_kobo=50_000, stock_quantity=5)

@pytest.fixture
def tomorrow():
    return timezone.localdate() + timedelta(days=1)

def create_test_booking(studio, equipment, tomorrow):
    start = make_aware_datetime(tomorrow, 10)
    end = make_aware_datetime(tomorrow, 12)
    return create_booking(
        studio=studio,
        start_time=start,
        end_time=end,
        equipment_items=[{"id": str(equipment.id), "quantity": 1}],
        customer_full_name="Test User",
        customer_email="test@example.com",
        customer_phone="123",
        terms_accepted_at=timezone.now(),
    )


# ---------------------------------------------------------------------------
# 1. Booking Awaiting Payment
# ---------------------------------------------------------------------------
def test_booking_creation_queues_awaiting_payment_email(studio, equipment, tomorrow):
    booking = create_test_booking(studio, equipment, tomorrow)
    
    assert booking.status == BookingStatus.PENDING_PAYMENT
    assert EmailOutbox.objects.filter(notification_type="awaiting_payment").count() == 1
    
    email = EmailOutbox.objects.get(notification_type="awaiting_payment")
    assert email.recipient_email == "test@example.com"
    assert booking.reference in email.subject
    # The link must carry the guest token, otherwise checkout cannot start.
    assert f"token={booking.access_token}" in email.text_content
    assert f"ref={booking.reference}" in email.text_content


# ---------------------------------------------------------------------------
# 2 & 3. Booking Confirmation & Payment Receipt (Unified)
# ---------------------------------------------------------------------------
@patch("apps.payments.services.paystack_client.verify_transaction")
def test_payment_verification_queues_confirmation_and_admin_emails(mock_verify, studio, equipment, tomorrow):
    booking = create_test_booking(studio, equipment, tomorrow)
    payment = Payment.objects.create(
        booking=booking, paystack_reference="REF-123", amount_kobo=250_000,
        currency="NGN", status=PaymentStatus.INITIALIZED,
    )
    
    mock_verify.return_value = {
        "reference": "REF-123", "amount": 250_000, "currency": "NGN",
        "status": "success", "id": "TXN-123", "channel": "card",
        "paid_at": "2026-11-12T10:05:00.000Z",
    }

    verify_and_process_payment(reference="REF-123", access_token=booking.access_token)
    
    assert EmailOutbox.objects.filter(notification_type="booking_confirmed_and_receipt").count() == 1
    assert EmailOutbox.objects.filter(notification_type="admin_new_confirmed_booking").count() == 1
    
    booking.refresh_from_db()
    assert booking.status == BookingStatus.CONFIRMED


# ---------------------------------------------------------------------------
# Idempotency: Duplicate Verification
# ---------------------------------------------------------------------------
@patch("apps.payments.services.paystack_client.verify_transaction")
def test_duplicate_verification_does_not_queue_duplicate_emails(mock_verify, studio, equipment, tomorrow):
    booking = create_test_booking(studio, equipment, tomorrow)
    Payment.objects.create(
        booking=booking, paystack_reference="REF-IDEM", amount_kobo=250_000,
        currency="NGN", status=PaymentStatus.INITIALIZED,
    )
    
    mock_verify.return_value = {
        "reference": "REF-IDEM", "amount": 250_000, "currency": "NGN",
        "status": "success", "id": "TXN-IDEM", "channel": "card",
    }

    # First verification
    verify_and_process_payment(reference="REF-IDEM", access_token=booking.access_token)
    initial_count = EmailOutbox.objects.count()
    
    # Second verification (simulating webhook + callback)
    verify_and_process_payment(reference="REF-IDEM", access_token=booking.access_token)
    
    # No new emails should be queued
    assert EmailOutbox.objects.count() == initial_count


# ---------------------------------------------------------------------------
# 5. Administrator Notifications: Manual Review
# ---------------------------------------------------------------------------
@patch("apps.payments.services.paystack_client.verify_transaction")
def test_late_payment_queues_admin_review_email(mock_verify, studio, equipment, tomorrow):
    booking = create_test_booking(studio, equipment, tomorrow)
    
    # Expire the booking and take the slot
    booking.status = BookingStatus.EXPIRED
    booking.save()
    
    start = make_aware_datetime(tomorrow, 10)
    end = make_aware_datetime(tomorrow, 12)
    Booking.objects.create(
        studio=studio, customer_full_name="Other", customer_email="other@test.com",
        customer_phone="123", start_time=start, end_time=end, duration_hours=2,
        studio_hourly_price_kobo=100_000, studio_subtotal_kobo=200_000,
        equipment_subtotal_kobo=0, total_amount_kobo=200_000,
        status=BookingStatus.CONFIRMED, terms_accepted_at=timezone.now(),
    )
    
    payment = Payment.objects.create(
        booking=booking, paystack_reference="REF-LATE", amount_kobo=250_000,
        currency="NGN", status=PaymentStatus.INITIALIZED,
    )
    
    mock_verify.return_value = {
        "reference": "REF-LATE", "amount": 250_000, "currency": "NGN",
        "status": "success", "id": "TXN-LATE", "channel": "card",
    }

    verify_and_process_payment(reference="REF-LATE", access_token=booking.access_token)
    
    assert EmailOutbox.objects.filter(notification_type="admin_requires_review").count() == 1
    assert EmailOutbox.objects.filter(notification_type="booking_confirmed_and_receipt").count() == 0
    
    payment.refresh_from_db()
    assert payment.status == PaymentStatus.REQUIRES_REVIEW


# ---------------------------------------------------------------------------
# 4. Booking Expiration & Idempotency
# ---------------------------------------------------------------------------
def test_booking_expiration_queues_expired_email(studio, equipment, tomorrow):
    booking = create_test_booking(studio, equipment, tomorrow)
    
    # Manually expire the hold
    booking.payment_hold_expires_at = timezone.now() - timedelta(minutes=1)
    booking.save()
    
    expire_pending_bookings_batch()
    
    assert EmailOutbox.objects.filter(notification_type="booking_expired").count() == 1

def test_repeated_expiration_does_not_queue_duplicate_emails(studio, equipment, tomorrow):
    booking = create_test_booking(studio, equipment, tomorrow)
    booking.payment_hold_expires_at = timezone.now() - timedelta(minutes=1)
    booking.save()
    
    expire_pending_bookings_batch()
    initial_count = EmailOutbox.objects.count()
    
    # Run expiration again
    expire_pending_bookings_batch()
    
    assert EmailOutbox.objects.count() == initial_count


# ---------------------------------------------------------------------------
# 6. Administrative Cancellation
# ---------------------------------------------------------------------------
def test_admin_cancellation_queues_cancelled_email(studio, equipment, tomorrow):
    booking = create_test_booking(studio, equipment, tomorrow)
    
    cancel_booking(booking=booking, reason="Studio maintenance")
    
    assert EmailOutbox.objects.filter(notification_type="booking_cancelled").count() == 1
    email = EmailOutbox.objects.get(notification_type="booking_cancelled")
    assert "Studio maintenance" in email.html_content


# ---------------------------------------------------------------------------
# 7. Transaction & Delivery Safety
# ---------------------------------------------------------------------------
@patch("apps.notifications.services.send_email")
def test_email_provider_failure_does_not_undo_booking(mock_send, studio, equipment, tomorrow):
    """If Resend fails, the booking must remain CONFIRMED."""
    booking = create_test_booking(studio, equipment, tomorrow)
    Payment.objects.create(
        booking=booking, paystack_reference="REF-FAIL", amount_kobo=250_000,
        currency="NGN", status=PaymentStatus.INITIALIZED,
    )
    
    with patch("apps.payments.services.paystack_client.verify_transaction") as mock_verify:
        mock_verify.return_value = {
            "reference": "REF-FAIL", "amount": 250_000, "currency": "NGN",
            "status": "success", "id": "TXN-FAIL", "channel": "card",
        }
        verify_and_process_payment(reference="REF-FAIL", access_token=booking.access_token)
    
    # Simulate provider failure during outbox processing
    mock_send.side_effect = Exception("500 Internal Server Error")
    
    from apps.notifications.services import process_email_outbox_batch
    process_email_outbox_batch()
    
    # Business logic remains intact
    booking.refresh_from_db()
    assert booking.status == BookingStatus.CONFIRMED
    
    # Email is marked failed for retry
    email = EmailOutbox.objects.get(notification_type="booking_confirmed_and_receipt")
    assert email.status == EmailOutboxStatus.FAILED
    assert email.attempt_count == 1