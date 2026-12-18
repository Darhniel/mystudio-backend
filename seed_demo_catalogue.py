"""One-off demo seed for local frontend verification.

Creates a small, clearly-demo catalogue and deactivates every other studio so
the demo row is the only active one. Safe to re-run: rows are matched by their
unique slug/name and updated in place.

Run from the repository root with the development settings::

    python seed_demo_catalogue.py
"""

import os

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")
django.setup()

from django.db import transaction  # noqa: E402

from apps.studios.models import Studio, StudioImage  # noqa: E402
from apps.studios.services import deactivate_studio  # noqa: E402

STUDIOS = [
    {
        "name": "My Studio - Surulere",
        "slug": "my-studio-surulere",
        "description": (
            "A sun-drenched industrial loft in the heart of Victoria Island. "
            "Floor-to-ceiling north-facing windows, exposed brick and a warm "
            "minimal palette make it ideal for editorial, portrait and "
            "lifestyle work.\n\n"
            "The space includes a client lounge, a private changing room and a "
            "fully stocked kitchenette, so a full-day shoot runs without "
            "leaving the building."
        ),
        "hourly_rate_kobo": 1500000,
        "capacity": 2,
        "amenities": [
            "Floor-to-ceiling windows",
            "Client lounge",
            "Private changing room",
            "Kitchenette",
            "High-speed WiFi",
            "Air conditioning",
            "Secure parking",
            "Bluetooth sound system",
        ],
        "images": [
            (
                "https://images.unsplash.com/photo-1497366754035-f200968a6e72"
                "?auto=format&fit=crop&w=1400&q=80",
                "The Loft Studio main floor with natural light",
            ),
            (
                "https://images.unsplash.com/photo-1497366811353-6870744d04b2"
                "?auto=format&fit=crop&w=1400&q=80",
                "The Loft Studio lounge and workspace",
            ),
            (
                "https://images.unsplash.com/photo-1524758631624-e2822e304c36"
                "?auto=format&fit=crop&w=1400&q=80",
                "The Loft Studio seating area",
            ),
        ],
    },
]


def run():
    created_studios = 0
    updated_studios = 0
    created_images = 0
    updated_images = 0
    deactivated_studios = 0

    seed_slugs = {data["slug"] for data in STUDIOS}

    with transaction.atomic():
        for data in STUDIOS:
            images = data["images"]
            studio, was_created = Studio.objects.update_or_create(
                slug=data["slug"],
                defaults={
                    "name": data["name"],
                    "description": data["description"],
                    "hourly_rate_kobo": data["hourly_rate_kobo"],
                    "capacity": data["capacity"],
                    "amenities": data["amenities"],
                    "is_active": True,
                },
            )
            if was_created:
                created_studios += 1
            else:
                updated_studios += 1

            # Never re-add the Unsplash placeholders once real photos have
            # been uploaded; the seed may be re-run after a photographer
            # delivery.
            if not studio.images.exists():
                for index, (url, alt) in enumerate(images):
                    _, image_created = StudioImage.objects.update_or_create(
                        cloudinary_public_id=f"demo/{data['slug']}-{index}",
                        defaults={
                            "studio": studio,
                            "image_url": url,
                            "alt_text": alt,
                            "display_order": index,
                        },
                    )
                    if image_created:
                        created_images += 1
                    else:
                        updated_images += 1

        # The demo catalogue is meant to be the only studio customers can see.
        # Deactivate rather than delete so any existing bookings and images keep
        # valid references; the public catalogue already hides inactive rows.
        for stale_studio in Studio.objects.exclude(slug__in=seed_slugs).filter(
            is_active=True
        ):
            deactivate_studio(studio=stale_studio)
            deactivated_studios += 1

    print(
        f"Seeded {created_studios} new studios ({updated_studios} updated) and "
        f"{created_images} new images ({updated_images} updated)."
    )
    print(f"Deactivated {deactivated_studios} other studio(s).")


run()
