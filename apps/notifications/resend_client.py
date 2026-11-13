"""Resend API client adapter.

Keeps provider integration isolated so it can be replaced without touching
business logic. Uses the official Resend Python SDK.
"""

import logging
import resend
from django.conf import settings

logger = logging.getLogger("mystudio.notifications")


class ResendClientError(Exception):
    """Custom exception for Resend API failures."""

    pass


def send_email(*, to: str, subject: str, html: str, text: str) -> dict:
    """Send an email via Resend. Raises ResendClientError on failure."""
    api_key = getattr(settings, "RESEND_API_KEY", "")

    if not api_key or api_key == "re_test_placeholder":
        logger.info(f"[DEV EMAIL MOCK] To: {to} | Subject: {subject}")
        return {"id": "mock-dev-id"}

    resend.api_key = api_key

    try:
        params = {
            "from": settings.DEFAULT_FROM_EMAIL,
            "to": [to],
            "subject": subject,
            "html": html,
            "text": text,
        }
        response = resend.Emails.send(params)
        return response
    except Exception as e:
        error_msg = str(e)
        # Resend returns 400/401/422 for permanent failures (bad request, auth, validation)
        if any(code in error_msg for code in ["400", "401", "422"]):
            logger.error(f"Resend permanent failure: {error_msg}")
            raise ResendClientError(f"Permanent failure: {error_msg}")

        logger.error(f"Resend temporary failure: {error_msg}")
        raise ResendClientError(f"Temporary failure: {error_msg}")
