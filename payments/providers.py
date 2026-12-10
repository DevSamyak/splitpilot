from typing import Any

import razorpay
import requests
from django.conf import settings
from razorpay.errors import BadRequestError, GatewayError, ServerError, SignatureVerificationError

MAX_REFERENCE_ID_LENGTH = 40
DEFAULT_TIMEOUT_SECONDS = 10


class PaymentProviderError(RuntimeError):
    """Raised when a payment provider operation cannot be completed."""


class InvalidWebhookSignature(PaymentProviderError):
    """Raised when a webhook payload fails signature verification."""


class RazorpayProvider:
    """Thin wrapper around the Razorpay Test Mode Payment Links SDK."""

    def __init__(
        self,
        *,
        key_id: str | None = None,
        key_secret: str | None = None,
        webhook_secret: str | None = None,
        client: Any = None,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._key_id = settings.RAZORPAY_KEY_ID if key_id is None else key_id
        self._key_secret = settings.RAZORPAY_KEY_SECRET if key_secret is None else key_secret
        self._webhook_secret = settings.RAZORPAY_WEBHOOK_SECRET if webhook_secret is None else webhook_secret
        self._client = client
        self._timeout = timeout

    def create_link(
        self,
        *,
        amount_paise: int,
        reference_id: str,
        description: str,
        callback_url: str,
    ) -> tuple[str, str]:
        """Create a Razorpay Test Mode Standard Payment Link and return (link_id, short_url)."""
        if isinstance(amount_paise, bool) or not isinstance(amount_paise, int) or amount_paise <= 0:
            raise PaymentProviderError("Payment amount must be a positive integer in paise.")
        reference_id = reference_id.strip()
        if not 1 <= len(reference_id) <= MAX_REFERENCE_ID_LENGTH:
            raise PaymentProviderError(f"Payment reference_id must be 1 to {MAX_REFERENCE_ID_LENGTH} characters.")
        description = description.strip()
        if not description:
            raise PaymentProviderError("Payment description is required.")
        callback_url = callback_url.strip()
        if not callback_url.startswith(("https://", "http://")):
            raise PaymentProviderError("Payment callback_url must be an HTTP(S) URL.")

        payload = {
            "amount": amount_paise,
            "currency": "INR",
            "accept_partial": False,
            "reference_id": reference_id,
            "description": description,
            "callback_url": callback_url,
            "callback_method": "get",
            "notify": {"sms": False, "email": False},
            "reminder_enable": False,
        }
        response = self._call_sdk(self._get_client().payment_link.create, payload, timeout=self._timeout)
        if not isinstance(response, dict) or not response.get("id") or not response.get("short_url"):
            raise PaymentProviderError("Razorpay returned an incomplete payment link response.")
        return str(response["id"]), str(response["short_url"])

    def cancel_link(self, link_id: str) -> None:
        """Cancel an unpaid Razorpay Payment Link by its ID."""
        link_id = link_id.strip()
        if not link_id:
            raise PaymentProviderError("Payment link ID is required.")
        self._call_sdk(self._get_client().payment_link.cancel, link_id, timeout=self._timeout)

    def fetch_link(self, link_id: str) -> dict[str, Any]:
        """Fetch current status and details for a Razorpay Payment Link."""
        link_id = link_id.strip()
        if not link_id:
            raise PaymentProviderError("Payment link ID is required.")
        response = self._call_sdk(self._get_client().payment_link.fetch, link_id, timeout=self._timeout)
        if not isinstance(response, dict) or not response.get("id"):
            raise PaymentProviderError("Razorpay returned an incomplete payment link response.")
        return response

    def verify_signature(self, raw_body: str, signature: str) -> None:
        """Verify a Razorpay webhook signature against the raw UTF-8 request body."""
        secret = self._webhook_secret.strip()
        if not secret:
            raise PaymentProviderError("RAZORPAY_WEBHOOK_SECRET is not configured.")
        if not isinstance(raw_body, str) or not raw_body:
            raise InvalidWebhookSignature("Webhook body must be a non-empty string.")
        if not isinstance(signature, str) or not signature.strip():
            raise InvalidWebhookSignature("Missing Razorpay webhook signature.")

        utility = self._client.utility if self._client is not None else razorpay.Utility()
        try:
            utility.verify_webhook_signature(raw_body, signature.strip(), secret)
        except SignatureVerificationError as exc:
            raise InvalidWebhookSignature("Invalid Razorpay webhook signature.") from exc

    def _get_client(self) -> Any:
        key_id = self._key_id.strip()
        if key_id and not key_id.startswith("rzp_test_"):
            raise PaymentProviderError("Only Razorpay Test Mode keys (rzp_test_*) are allowed.")
        if self._client is not None:
            return self._client
        key_secret = self._key_secret.strip()
        if not key_id or not key_secret:
            raise PaymentProviderError("Razorpay Test Mode credentials are not configured.")
        self._client = razorpay.Client(auth=(key_id, key_secret))
        return self._client

    def _call_sdk(self, method: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return method(*args, **kwargs)
        except (BadRequestError, GatewayError, ServerError, requests.exceptions.RequestException) as exc:
            raise PaymentProviderError("Razorpay API request failed.") from exc


def get_payment_provider() -> RazorpayProvider:
    """Return the configured payment provider instance (or a test factory override)."""
    factory = getattr(settings, "PAYMENT_PROVIDER_FACTORY", None)
    if callable(factory):
        return factory()
    return RazorpayProvider()


def create_link(
    *,
    amount_paise: int,
    reference_id: str,
    description: str,
    callback_url: str,
) -> tuple[str, str]:
    """Create a Razorpay Test Mode Payment Link using configured settings."""
    return get_payment_provider().create_link(
        amount_paise=amount_paise,
        reference_id=reference_id,
        description=description,
        callback_url=callback_url,
    )


def cancel_link(link_id: str) -> None:
    """Cancel a Razorpay Payment Link using configured settings."""
    get_payment_provider().cancel_link(link_id)


def fetch_link(link_id: str) -> dict[str, Any]:
    """Fetch a Razorpay Payment Link using configured settings."""
    return get_payment_provider().fetch_link(link_id)


def verify_signature(raw_body: str, signature: str) -> None:
    """Verify a Razorpay webhook signature using configured settings."""
    RazorpayProvider().verify_signature(raw_body, signature)
