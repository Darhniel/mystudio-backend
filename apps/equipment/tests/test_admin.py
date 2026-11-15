"""Django admin integration for the equipment catalogue."""

import pytest
from django.urls import reverse

from apps.equipment.models import Equipment
from apps.equipment.tests.factories import make_equipment

pytestmark = pytest.mark.django_db


def test_changelist_lists_equipment(client, admin_user):
    make_equipment(name="Admin Camera")
    client.force_login(admin_user)

    response = client.get(reverse("admin:equipment_equipment_changelist"))

    assert response.status_code == 200
    assert "Admin Camera" in response.content.decode()


def test_equipment_can_be_created_in_admin(client, admin_user):
    client.force_login(admin_user)

    response = client.post(
        reverse("admin:equipment_equipment_add"),
        {
            "name": "Admin Created Camera",
            "description": "",
            "fixed_price_kobo": "150000",
            "stock_quantity": "4",
            "is_active": "on",
        },
    )

    assert response.status_code == 302
    equipment = Equipment.objects.get(name="Admin Created Camera")
    assert equipment.fixed_price_kobo == 150_000
    assert equipment.stock_quantity == 4


def test_deactivate_action_keeps_the_row(client, admin_user):
    equipment = make_equipment()
    client.force_login(admin_user)

    response = client.post(
        reverse("admin:equipment_equipment_changelist"),
        {
            "action": "deactivate_selected_equipment",
            "_selected_action": [str(equipment.pk)],
            "index": "0",
            "select_across": "0",
        },
    )

    assert response.status_code == 302
    equipment.refresh_from_db()
    assert equipment.is_active is False
    assert Equipment.objects.filter(pk=equipment.pk).exists()


def test_admin_refuses_hard_delete(client, admin_user):
    equipment = make_equipment()
    client.force_login(admin_user)

    response = client.get(
        reverse("admin:equipment_equipment_delete", args=[equipment.pk])
    )

    assert response.status_code == 403
