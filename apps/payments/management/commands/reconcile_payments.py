"""Re-verify payments that never reached a terminal state."""

from django.core.management.base import BaseCommand

from apps.payments.services import reconcile_stale_payments


class Command(BaseCommand):
    help = (
        "Ask Paystack for the authoritative status of payments stuck in a "
        "non-terminal state (closed browser, lost callback, missed webhook)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--older-than-minutes",
            type=int,
            default=30,
            help="Only reconcile payments created at least this long ago.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=100,
            help="Maximum number of payments to check in one run.",
        )

    def handle(self, *args, **options):
        result = reconcile_stale_payments(
            older_than_minutes=options["older_than_minutes"],
            limit=options["limit"],
        )
        self.stdout.write(
            self.style.SUCCESS(
                "Checked {checked} payments ({resolved} resolved, {failed} failed).".format(
                    **result
                )
            )
        )
