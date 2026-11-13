"""Sanity checks for the Paystack HTTP client wiring."""

import requests as requests_module

from apps.payments import paystack_client


def test_client_uses_the_requests_library():
    """Regression guard: importing ``requests`` from django.contrib.sites
    raises ImportError at runtime and breaks every real Paystack call."""
    assert paystack_client.requests is requests_module
    assert hasattr(paystack_client.requests, "exceptions")
