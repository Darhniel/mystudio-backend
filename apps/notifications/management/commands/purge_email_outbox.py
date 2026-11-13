"""Delete delivered and dead outbox emails past the retention window."""

from django.core.management.base import BaseCommand

from apps.notifications.services import purge_email_outbox


class Command(BaseCommand):
    help = "Purge SENT and DEAD emails older than the retention window."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=30,
            help="Retention window in days (default: 30).",
        )

    def handle(self, *args, **options):
        days = options["days"]
        if days < 1:
            self.stderr.write(self.style.ERROR("--days must be at least 1."))
            return

        deleted = purge_email_outbox(older_than_days=days)
        self.stdout.write(
            self.style.SUCCESS(f"Purged {deleted} outbox email(s) older than {days} days.")
        )
