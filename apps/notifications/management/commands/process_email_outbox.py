"""Management command to process the email outbox."""

from django.core.management.base import BaseCommand
from apps.notifications.services import process_email_outbox_batch


class Command(BaseCommand):
    help = "Process and send queued emails from the EmailOutbox."

    def add_arguments(self, parser):
        parser.add_argument(
            "--batch-size",
            type=int,
            default=50,
            help="Number of emails to process in each run (default: 50).",
        )

    def handle(self, *args, **options):
        batch_size = options["batch_size"]
        self.stdout.write(f"Processing email outbox (batch size: {batch_size})...")

        try:
            count = process_email_outbox_batch(batch_size=batch_size)
            self.stdout.write(self.style.SUCCESS(f"Successfully sent {count} emails."))
        except Exception as e:
            self.stderr.write(self.style.ERROR(f"Error processing outbox: {e}"))
            raise
