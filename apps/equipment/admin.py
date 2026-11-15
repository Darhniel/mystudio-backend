"""Django admin registration for the equipment catalogue.

The API is the primary management surface; the admin mirrors the same rules.
Image fields are read-only because uploads, replacements and removals must go
through ``apps.equipment.services`` so Cloudinary and PostgreSQL stay in sync.
The delete action deactivates instead of removing the row, keeping booking
history valid.
"""

from django.contrib import admin, messages

from apps.equipment.models import Equipment
from apps.equipment.services import deactivate_equipment


@admin.register(Equipment)
class EquipmentAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "fixed_price_kobo",
        "stock_quantity",
        "is_active",
        "created_at",
    )
    list_filter = ("is_active", "created_at")
    search_fields = ("name", "description")
    readonly_fields = (
        "id",
        "image_url",
        "cloudinary_public_id",
        "created_at",
        "updated_at",
    )
    ordering = ("name",)
    actions = ("deactivate_selected_equipment",)

    fieldsets = (
        (None, {"fields": ("id", "name", "description")}),
        ("Pricing and stock", {"fields": ("fixed_price_kobo", "stock_quantity")}),
        (
            "Image",
            {
                "fields": ("image_url", "cloudinary_public_id"),
                "description": (
                    "Images are uploaded, replaced and removed through the API "
                    "so Cloudinary and the database stay in sync."
                ),
            },
        ),
        ("Catalogue", {"fields": ("is_active",)}),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )

    def has_delete_permission(self, request, obj=None):
        # Equipment deactivates instead of deleting so booking history keeps
        # valid references.
        return False

    @admin.action(description="Deactivate selected equipment (keeps booking history)")
    def deactivate_selected_equipment(self, request, queryset):
        deactivated = 0
        for equipment in queryset:
            if equipment.is_active:
                deactivate_equipment(equipment=equipment)
                deactivated += 1

        self.message_user(
            request,
            f"Deactivated {deactivated} item(s).",
            level=messages.SUCCESS,
        )
