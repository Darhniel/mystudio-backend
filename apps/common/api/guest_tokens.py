"""Helpers for guest (unauthenticated) access tokens.

Guests never have accounts. A high-entropy token issued at booking creation
authorizes reads and payments for that one booking. Tokens are accepted only
from the ``X-Booking-Token`` header: query strings leak into access logs,
browser history and ``Referer`` headers, so the former ``?token=`` fallback has
been removed.
"""

BOOKING_TOKEN_HEADER = "X-Booking-Token"


def get_booking_token(request) -> str | None:
    """Return the guest token from the ``X-Booking-Token`` header, if present."""
    return request.headers.get(BOOKING_TOKEN_HEADER)
