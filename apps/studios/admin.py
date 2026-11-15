"""Django admin registration for studios.

The API is the primary management surface; the admin mirrors the same rules.
Normal fields are edited through a ``ModelForm`` so ``Studio.clean()`` and the
field validators always run. The delete action deactivates instead of removing
the row, and images are read-only because uploads and deletions must go through
``apps.studios.services`` so Cloudinary and PostgreSQL stay in sync.
"""

from django import forms
from django.contrib import admin, messages

from apps.studios.models import Studio, StudioImage
from apps.studios.services import deactivate_studio


class StudioAdminForm(forms.ModelForm):
    """Admin form that lets a blank slug fall back to generation."""

    class Meta:
        model = Studio
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["slug"].required = False


class StudioImageInline(admin.TabularInline):
    """Read-only view of a studio's images.

    Image uploads and deletions are performed by the API, which coordinates
    Cloudinary and the database. Editing the rows here could leave an asset
    orphaned or a row pointing at a missing file.
    """

    model = StudioImage
    extra = 0
    can_delete = False
    fields = ("image_url", "alt_text", "display_order", "created_at")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Studio)
class StudioAdmin(admin.ModelAdmin):
    form = StudioAdminForm
    list_display = (
        "name",
        "slug",
        "hourly_rate_kobo",
        "capacity",
        "open_hour",
        "close_hour",
        "is_active",
        "created_at",
    )
    list_filter = ("is_active", "created_at")
    search_fields = ("name", "slug", "description")
    readonly_fields = ("id", "created_at", "updated_at")
    inlines = [StudioImageInline]
    ordering = ("name",)
    actions = ("deactivate_selected_studios",)

    fieldsets = (
        (None, {"fields": ("id", "name", "slug", "description")}),
        ("Pricing and capacity", {"fields": ("hourly_rate_kobo", "capacity")}),
        ("Operating hours", {"fields": ("open_hour", "close_hour")}),
        ("Catalogue", {"fields": ("amenities", "is_active")}),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )

    def has_delete_permission(self, request, obj=None):
        # Studios deactivate instead of deleting so bookings and images keep
        # valid references.
        return False

    @admin.action(description="Deactivate selected studios (keeps booking history)")
    def deactivate_selected_studios(self, request, queryset):
        deactivated = 0
        for studio in queryset:
            if studio.is_active:
                deactivate_studio(studio=studio)
                deactivated += 1

        self.message_user(
            request,
            f"Deactivated {deactivated} studio(s).",
            level=messages.SUCCESS,
        )
