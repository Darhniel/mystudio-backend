"""Read-side queries for the administrative dashboard.

All figures are aggregated in the database. Metrics are snapshots of the
current state of each record (for example, a refunded payment is counted as a
refund, not as revenue), which keeps the queries cheap and the numbers easy to
explain.
"""

from datetime import date, timedelta

from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate, TruncMonth
from django.utils import timezone

from apps.bookings.models import BlockedSlot, Booking, BookingStatus
from apps.payments.models import Payment, PaymentStatus
from apps.studios.models import Studio

#: Payment states that mean Paystack actually charged the customer.
CHARGED_STATUSES = (
    PaymentStatus.SUCCESS,
    PaymentStatus.REQUIRES_REVIEW,
    PaymentStatus.REFUND_PENDING,
    PaymentStatus.REFUNDED,
)

DEFAULT_PERIOD_DAYS = 30


def default_period() -> tuple[date, date]:
    """Return the default inclusive range: the last 30 days."""
    today = timezone.localdate()
    return today - timedelta(days=DEFAULT_PERIOD_DAYS - 1), today


def get_summary(*, start_date: date, end_date: date) -> dict:
    """Return headline booking, revenue and operations metrics."""
    bookings = Booking.objects.filter(
        created_at__date__range=(start_date, end_date)
    ).aggregate(
        total=Count("id"),
        pending_payment=Count(
            "id", filter=Q(status=BookingStatus.PENDING_PAYMENT)
        ),
        confirmed=Count("id", filter=Q(status=BookingStatus.CONFIRMED)),
        completed=Count("id", filter=Q(status=BookingStatus.COMPLETED)),
        cancelled=Count("id", filter=Q(status=BookingStatus.CANCELLED)),
        expired=Count("id", filter=Q(status=BookingStatus.EXPIRED)),
    )

    charged = Payment.objects.filter(
        status__in=CHARGED_STATUSES,
        paid_at__date__range=(start_date, end_date),
    ).aggregate(total=Sum("amount_kobo"))["total"] or 0

    refunded = Payment.objects.filter(
        status=PaymentStatus.REFUNDED,
        refunded_at__date__range=(start_date, end_date),
    ).aggregate(total=Sum("amount_kobo"))["total"] or 0

    return {
        "period": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
        },
        "bookings": bookings,
        "revenue": {
            "gross_kobo": charged,
            "refunded_kobo": refunded,
            "net_kobo": charged - refunded,
            "currency": "NGN",
        },
        "operations": {
            "payments_awaiting_review": Payment.objects.filter(
                status=PaymentStatus.REQUIRES_REVIEW
            ).count(),
            "active_studios": Studio.objects.filter(is_active=True).count(),
            "blocked_slots": BlockedSlot.objects.filter(
                start_time__date__range=(start_date, end_date)
            ).count(),
        },
    }


def get_revenue_series(
    *, start_date: date, end_date: date, group_by: str = "day"
) -> dict:
    """Return charged and refunded revenue grouped by day or month."""
    trunc = TruncDate if group_by == "day" else TruncMonth
    label_format = "%Y-%m-%d" if group_by == "day" else "%Y-%m"

    charged_rows = (
        Payment.objects.filter(
            status__in=CHARGED_STATUSES,
            paid_at__date__range=(start_date, end_date),
        )
        .annotate(bucket=trunc("paid_at"))
        .values("bucket")
        .annotate(amount_kobo=Sum("amount_kobo"))
        .order_by("bucket")
    )

    refunded_rows = (
        Payment.objects.filter(
            status=PaymentStatus.REFUNDED,
            refunded_at__date__range=(start_date, end_date),
        )
        .annotate(bucket=trunc("refunded_at"))
        .values("bucket")
        .annotate(amount_kobo=Sum("amount_kobo"))
        .order_by("bucket")
    )

    buckets: dict[str, dict] = {}
    for row in charged_rows:
        label = row["bucket"].strftime(label_format)
        buckets[label] = {
            "period": label,
            "gross_kobo": row["amount_kobo"] or 0,
            "refunded_kobo": 0,
            "net_kobo": row["amount_kobo"] or 0,
        }

    for row in refunded_rows:
        label = row["bucket"].strftime(label_format)
        bucket = buckets.setdefault(
            label,
            {"period": label, "gross_kobo": 0, "refunded_kobo": 0, "net_kobo": 0},
        )
        bucket["refunded_kobo"] = row["amount_kobo"] or 0

    for bucket in buckets.values():
        bucket["net_kobo"] = bucket["gross_kobo"] - bucket["refunded_kobo"]

    return {
        "period": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
        },
        "group_by": group_by,
        "currency": "NGN",
        "results": [buckets[label] for label in sorted(buckets)],
    }
