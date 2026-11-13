"""Mark confirmed bookings whose session has ended as completed.

Usage:
    python manage.py complete_past_bookings
    python manage.py complete_past_bookings --batch-size=50

Run this on a schedule (for example every five minutes) next to
``expire_pending_bookings``. It is idempotent: only ``confirmed`` bookings with
an ``end_time`` in the past are changed, so repeated runs are harmless.
"""

from django.core.management.base import BaseCommand

from apps.bookings.services import complete_past_bookings_batch


class Command(BaseCommand):
    help = "Mark confirmed bookings whose session has ended as completed."

    def add_arguments(self, parser):
        parser.add_argument(
            "--batch-size",
            type=int,
            default=100,
            help="Number of bookings to process in each batch (default: 100).",
        )

    def handle(self, *args, **options):
        batch_size = options["batch_size"]

        try:
            count = complete_past_bookings_batch(batch_size=batch_size)
        except Exception as exc:  # pragma: no cover - surfaced by the runner
            self.stderr.write(self.style.ERROR(f"Completion sweep failed: {exc}"))
            raise

        self.stdout.write(
            self.style.SUCCESS(f"Marked {count} past booking(s) as completed.")
        )
