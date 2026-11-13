"""Database models for the notifications app.

Implements the Transactional Outbox pattern to guarantee email delivery
without coupling it to the success of business transactions.
"""

import uuid
from django.db import models


class EmailOutboxStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    PROCESSING = "processing", "Processing"
    SENT = "sent", "Sent"
    FAILED = "failed", "Failed"
    DEAD = "dead", "Dead (no more retries)"


class EmailOutbox(models.Model):
    """Queued email awaiting delivery via the Resend API."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event_idempotency_key = models.CharField(
        max_length=255,
        unique=True,
        help_text="Unique key to prevent duplicate emails for the same event.",
    )
    recipient_email = models.EmailField()
    notification_type = models.CharField(max_length=50)
    booking_reference = models.CharField(max_length=50, blank=True, null=True)
    payment_reference = models.CharField(max_length=100, blank=True, null=True)

    subject = models.CharField(max_length=255)
    html_content = models.TextField(blank=True)
    text_content = models.TextField(blank=True)

    status = models.CharField(
        max_length=20,
        choices=EmailOutboxStatus.choices,
        default=EmailOutboxStatus.PENDING,
        db_index=True,
    )
    attempt_count = models.PositiveIntegerField(
        default=0,
        help_text="Number of delivery attempts made.",
    )
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    next_attempt_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text="Earliest time the retry sweep may pick this email up again.",
    )
    sent_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(
        blank=True,
        help_text="Sanitized error info. Never contains secrets or raw payloads.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("created_at",)
        indexes = [
            models.Index(
                fields=["status", "attempt_count", "created_at"],
                name="email_outbox_retry_idx",
            ),
            models.Index(
                fields=["event_idempotency_key"],
                name="email_outbox_idempotency_idx",
            ),
        ]

    def __str__(self):
        return f"Email to {self.recipient_email} ({self.status})"
