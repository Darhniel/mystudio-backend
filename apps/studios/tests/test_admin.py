"""Django admin integration for studios."""

import pytest
from django.urls import reverse

from apps.studios.models import Studio
from apps.studios.tests.factories import make_studio

pytestmark = pytest.mark.django_db


def test_changelist_lists_studios(client, admin_user):
    make_studio(name="Admin Studio")
    client.force_login(admin_user)

    response = client.get(reverse("admin:studios_studio_changelist"))

    assert response.status_code == 200
    assert "Admin Studio" in response.content.decode()


def test_studio_can_be_created_in_admin(client, admin_user):
    client.force_login(admin_user)

    response = client.post(
        reverse("admin:studios_studio_add"),
        {
            "name": "Admin Created Studio",
            "slug": "",
            "description": "",
            "hourly_rate_kobo": "250000",
            "capacity": "8",
            "open_hour": "9",
            "close_hour": "18",
            "amenities": '["WiFi"]',
            "is_active": "on",
            "images-TOTAL_FORMS": "0",
            "images-INITIAL_FORMS": "0",
            "images-MIN_NUM_FORMS": "0",
            "images-MAX_NUM_FORMS": "1000",
        },
    )

    assert response.status_code == 302
    studio = Studio.objects.get(name="Admin Created Studio")
    assert studio.slug == "admin-created-studio"
    assert studio.amenities == ["WiFi"]


def test_deactivate_action_keeps_the_row(client, admin_user):
    studio = make_studio()
    client.force_login(admin_user)

    response = client.post(
        reverse("admin:studios_studio_changelist"),
        {
            "action": "deactivate_selected_studios",
            "_selected_action": [str(studio.pk)],
            "index": "0",
            "select_across": "0",
        },
    )

    assert response.status_code == 302
    studio.refresh_from_db()
    assert studio.is_active is False
    # The row is retained so historical bookings still resolve.
    assert Studio.objects.filter(pk=studio.pk).exists()


def test_admin_refuses_hard_delete(client, admin_user):
    studio = make_studio()
    client.force_login(admin_user)

    response = client.get(
        reverse("admin:studios_studio_delete", args=[studio.pk])
    )

    assert response.status_code == 403
