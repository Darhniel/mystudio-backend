"""Django admin configuration for bookings.

Bookings are created and mutated through the service layer, which enforces
overlap checks, price snapshots, and status transitions. The admin is therefore
read-mostly: staff can inspect a booking and cancel it through the audited
action, but cannot hand-edit status or times and bypass the rules.
"""

from django.contrib import admin, messages
from django.core.exceptions import ValidationError

from apps.bookings.models import BlockedSlot, Booking, BookingEquipment
from apps.bookings.services import cancel_booking


class BookingEquipmentInline(admin.TabularInline):
    model = BookingEquipment
    extra = 0
    can_delete = False
    readonly_fields = ("equipment", "quantity", "unit_price_kobo", "subtotal_kobo")

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Booking)
class BookingAdmin(admin.ModelAdmin):
    list_display = (
        "reference",
        "studio",
        "customer_email",
        "status",
        "total_amount_kobo",
        "start_time",
        "created_at",
    )
    list_filter = ("status", "studio", "created_at")
    search_fields = ("reference", "customer_email", "customer_full_name")
    readonly_fields = (
        "id",
        "reference",
        "access_token",
        "studio",
        "studio_hourly_price_kobo",
        "studio_subtotal_kobo",
        "equipment_subtotal_kobo",
        "total_amount_kobo",
        "start_time",
        "end_time",
        "duration_hours",
        "status",
        "payment_hold_expires_at",
        "terms_accepted_at",
        "created_by",
        "cancellation_reason",
        "cancelled_by",
        "cancelled_at",
        "created_at",
        "updated_at",
    )
    inlines = [BookingEquipmentInline]
    ordering = ("-created_at",)
    actions = ("cancel_selected_bookings",)

    def has_add_permission(self, request):
        # Creation must go through the service (overlap + pricing + hold).
        return False

    def has_delete_permission(self, request, obj=None):
        # Booking history is financial history; cancel instead of deleting.
        return False

    @admin.action(description="Cancel selected bookings (with audit trail)")
    def cancel_selected_bookings(self, request, queryset):
        cancelled = 0
        skipped = 0
        for booking in queryset:
            try:
                cancel_booking(
                    booking=booking,
                    reason="Cancelled from Django admin",
                    cancelled_by=request.user,
                )
                cancelled += 1
            except ValidationError as exc:
                skipped += 1
                self.message_user(
                    request,
                    f"{booking.reference}: {exc.message_dict}",
                    level=messages.WARNING,
                )

        if cancelled:
            self.message_user(
                request,
                f"Cancelled {cancelled} booking(s).",
                level=messages.SUCCESS,
            )
        if skipped and not cancelled:
            self.message_user(
                request,
                "No bookings were cancelled.",
                level=messages.WARNING,
            )


@admin.register(BlockedSlot)
class BlockedSlotAdmin(admin.ModelAdmin):
    list_display = (
        "studio",
        "start_time",
        "end_time",
        "reason",
        "created_by",
        "created_at",
    )
    list_filter = ("studio", "created_at")
    search_fields = ("reason",)
    readonly_fields = (
        "id",
        "studio",
        "start_time",
        "end_time",
        "reason",
        "created_by",
        "created_at",
    )
    ordering = ("-start_time",)

    def has_add_permission(self, request):
        # Blocks must go through the service so they cannot overlap bookings.
        return False

    def has_change_permission(self, request, obj=None):
        return False
