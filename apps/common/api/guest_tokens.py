"""Helpers for guest (unauthenticated) access tokens.

Guests never have accounts. A high-entropy token issued at booking creation
authorizes reads and payments for that one booking. Tokens are accepted from a
request header first; the legacy query-string form is still supported so
existing links keep working, but it should not be used for new integrations
because query strings leak into access logs and referrers.
"""

BOOKING_TOKEN_HEADER = "X-Booking-Token"


def get_booking_token(request, *, query_param: str = "token") -> str | None:
    """Return the guest token from the header or the legacy query parameter."""
    token = request.headers.get(BOOKING_TOKEN_HEADER)
    if token:
        return token
    return request.query_params.get(query_param)
