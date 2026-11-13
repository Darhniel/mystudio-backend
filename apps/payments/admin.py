"""Django admin registration for payments.

Payment rows are append-only audit records. They must never be hand-edited,
because their status drives booking confirmation and refunds.
"""

from django.contrib import admin

from apps.payments.models import Payment, WebhookEvent


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = (
        "paystack_reference",
        "booking",
        "status",
        "amount_kobo",
        "currency",
        "payment_channel",
        "created_at",
    )
    list_filter = ("status", "currency", "payment_channel", "created_at")
    search_fields = (
        "paystack_reference",
        "paystack_transaction_id",
        "booking__reference",
        "booking__customer_email",
    )
    readonly_fields = (
        "id",
        "booking",
        "paystack_reference",
        "paystack_transaction_id",
        "amount_kobo",
        "currency",
        "status",
        "payment_channel",
        "initialized_at",
        "paid_at",
        "verified_at",
        "gateway_response",
        "review_reason",
        "refund_reason",
        "refund_reference",
        "refunded_at",
        "created_at",
        "updated_at",
    )
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(WebhookEvent)
class WebhookEventAdmin(admin.ModelAdmin):
    list_display = (
        "event_type",
        "transaction_reference",
        "status",
        "received_at",
        "processed_at",
    )
    list_filter = ("status", "event_type", "received_at")
    search_fields = ("transaction_reference", "event_fingerprint")
    readonly_fields = (
        "id",
        "event_fingerprint",
        "event_type",
        "transaction_reference",
        "status",
        "received_at",
        "processed_at",
        "error_message",
        "raw_payload",
    )
    ordering = ("-received_at",)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
