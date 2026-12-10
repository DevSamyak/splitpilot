import hashlib
import hmac
import os
import subprocess
import sys
from pathlib import Path

import pytest
import requests
from razorpay.errors import BadRequestError, GatewayError, ServerError

from payments.providers import (
    InvalidWebhookSignature,
    PaymentProviderError,
    RazorpayProvider,
    cancel_link,
    create_link,
    fetch_link,
    get_payment_provider,
    verify_signature,
)


_DEFAULT_LINK_RESPONSE = {"id": "plink_test_1", "short_url": "https://rzp.io/i/test1"}
_DEFAULT_FETCH_RESPONSE = {
    "id": "plink_test_1",
    "reference_id": "sp-1",
    "amount": 50000,
    "amount_paid": 50000,
    "currency": "INR",
    "status": "paid",
    "short_url": "https://rzp.io/i/test1",
}


class FakePaymentLinkResource:
    def __init__(self, *, create_response=_DEFAULT_LINK_RESPONSE, fetch_response=_DEFAULT_FETCH_RESPONSE, error=None):
        self.create_calls = []
        self.cancel_calls = []
        self.fetch_calls = []
        self._create_response = create_response
        self._fetch_response = fetch_response
        self._error = error

    def create(self, data, **kwargs):
        self.create_calls.append((data, kwargs))
        if self._error is not None:
            raise self._error
        return self._create_response

    def cancel(self, link_id, **kwargs):
        self.cancel_calls.append((link_id, kwargs))
        if self._error is not None:
            raise self._error
        return {"id": link_id, "status": "cancelled"}

    def fetch(self, link_id, **kwargs):
        self.fetch_calls.append((link_id, kwargs))
        if self._error is not None:
            raise self._error
        return self._fetch_response


class FakeRazorpayClient:
    def __init__(self, *, create_response=_DEFAULT_LINK_RESPONSE, fetch_response=_DEFAULT_FETCH_RESPONSE, error=None):
        self.payment_link = FakePaymentLinkResource(
            create_response=create_response,
            fetch_response=fetch_response,
            error=error,
        )


def test_create_link_sends_expected_payload_and_timeout():
    fake_client = FakeRazorpayClient()
    provider = RazorpayProvider(key_id="rzp_test_abc", key_secret="secret", client=fake_client)

    link_id, short_url = provider.create_link(
        amount_paise=50000,
        reference_id=" trial-123 ",
        description=" Dinner split ",
        callback_url="https://example.test/callback",
    )

    assert (link_id, short_url) == ("plink_test_1", "https://rzp.io/i/test1")
    assert fake_client.payment_link.create_calls == [
        (
            {
                "amount": 50000,
                "currency": "INR",
                "accept_partial": False,
                "reference_id": "trial-123",
                "description": "Dinner split",
                "callback_url": "https://example.test/callback",
                "callback_method": "get",
                "notify": {"sms": False, "email": False},
                "reminder_enable": False,
            },
            {"timeout": 10},
        )
    ]


@pytest.mark.parametrize(
    "overrides",
    [
        {"amount_paise": 0},
        {"amount_paise": -500},
        {"amount_paise": 500.0},
        {"amount_paise": True},
        {"reference_id": ""},
        {"reference_id": "   "},
        {"reference_id": "r" * 41},
        {"description": "  "},
        {"callback_url": "/relative"},
        {"callback_url": "ftp://example.test/cb"},
    ],
)
def test_create_link_rejects_invalid_inputs_before_calling_sdk(overrides):
    fake_client = FakeRazorpayClient()
    provider = RazorpayProvider(key_id="rzp_test_abc", key_secret="secret", client=fake_client)
    params = {
        "amount_paise": 1000,
        "reference_id": "ref-1",
        "description": "Tea",
        "callback_url": "https://example.test/cb",
    } | overrides

    with pytest.raises(PaymentProviderError):
        provider.create_link(**params)

    assert fake_client.payment_link.create_calls == []


@pytest.mark.parametrize("bad_response", [{}, {"id": "plink_1"}, {"short_url": "https://rzp.io/i/x"}, "unexpected"])
def test_create_link_rejects_incomplete_response(bad_response):
    fake_client = FakeRazorpayClient(create_response=bad_response)
    provider = RazorpayProvider(key_id="rzp_test_abc", key_secret="secret", client=fake_client)

    with pytest.raises(PaymentProviderError):
        provider.create_link(
            amount_paise=1000,
            reference_id="ref-1",
            description="Tea",
            callback_url="https://example.test/cb",
        )


def test_cancel_link_passes_id_and_timeout():
    fake_client = FakeRazorpayClient()
    provider = RazorpayProvider(key_id="rzp_test_abc", key_secret="secret", client=fake_client)

    provider.cancel_link(" plink_test_1 ")

    assert fake_client.payment_link.cancel_calls == [("plink_test_1", {"timeout": 10})]
    with pytest.raises(PaymentProviderError):
        provider.cancel_link("   ")


@pytest.mark.parametrize(
    "sdk_error",
    [
        BadRequestError("secret-leak-check invalid request"),
        GatewayError("gateway down"),
        ServerError("server error"),
        requests.exceptions.Timeout("read timed out"),
        requests.exceptions.ConnectionError("dns failed"),
    ],
)
def test_sdk_and_network_errors_translate_to_payment_provider_error(sdk_error):
    fake_client = FakeRazorpayClient(error=sdk_error)
    provider = RazorpayProvider(key_id="rzp_test_abc", key_secret="secret", client=fake_client)

    with pytest.raises(PaymentProviderError) as create_exc:
        provider.create_link(
            amount_paise=1000,
            reference_id="ref-1",
            description="Tea",
            callback_url="https://example.test/cb",
        )
    assert "secret-leak-check" not in str(create_exc.value)

    with pytest.raises(PaymentProviderError):
        provider.cancel_link("plink_test_1")


def test_rejects_missing_credentials_and_live_keys(settings):
    settings.RAZORPAY_KEY_ID = ""
    settings.RAZORPAY_KEY_SECRET = ""
    with pytest.raises(PaymentProviderError):
        create_link(
            amount_paise=1000,
            reference_id="ref-1",
            description="Tea",
            callback_url="https://example.test/cb",
        )
    with pytest.raises(PaymentProviderError):
        cancel_link("plink_test_1")

    live_provider = RazorpayProvider(key_id="rzp_live_123", key_secret="secret")
    with pytest.raises(PaymentProviderError):
        live_provider.create_link(
            amount_paise=1000,
            reference_id="ref-1",
            description="Tea",
            callback_url="https://example.test/cb",
        )


def test_settings_refuses_live_razorpay_key_at_startup():
    env = os.environ | {
        "DJANGO_SECRET_KEY": "test-secret-key-for-startup-check-only",
        "DATABASE_URL": "postgresql://splitpilot:splitpilot@127.0.0.1:5432/splitpilot",
        "RAZORPAY_KEY_ID": "rzp_live_forbidden",
    }
    result = subprocess.run(
        [sys.executable, "-c", "import django; django.setup()"],
        cwd=Path(__file__).resolve().parent.parent,
        env=env | {"DJANGO_SETTINGS_MODULE": "config.settings"},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "rzp_test_" in result.stderr
    assert "rzp_live_forbidden" not in result.stderr


def test_verify_signature_accepts_valid_hmac_and_rejects_tampered_or_missing(settings):
    secret = "whsec_test_only_123"
    settings.RAZORPAY_WEBHOOK_SECRET = secret
    raw_body = '{"event":"payment_link.paid","payload":{"payment":{"entity":{"amount":50000}}}}'
    valid_sig = hmac.new(secret.encode("utf-8"), raw_body.encode("utf-8"), hashlib.sha256).hexdigest()

    verify_signature(raw_body, valid_sig)

    for bad_body, bad_sig in [
        (raw_body, "0" * 64),
        (raw_body, ""),
        (raw_body + " ", valid_sig),
        ("", valid_sig),
        (b"{}", valid_sig),
    ]:
        with pytest.raises(InvalidWebhookSignature):
            verify_signature(bad_body, bad_sig)  # type: ignore[arg-type]

    settings.RAZORPAY_WEBHOOK_SECRET = ""
    with pytest.raises(PaymentProviderError) as exc_info:
        verify_signature(raw_body, valid_sig)
    assert not isinstance(exc_info.value, InvalidWebhookSignature)


def test_fetch_link_passes_id_timeout_and_returns_payload():
    fake_client = FakeRazorpayClient()
    provider = RazorpayProvider(key_id="rzp_test_abc", key_secret="secret", client=fake_client, timeout=7)

    result = provider.fetch_link(" plink_test_1 ")

    assert result == _DEFAULT_FETCH_RESPONSE
    assert fake_client.payment_link.fetch_calls == [("plink_test_1", {"timeout": 7})]


@pytest.mark.parametrize("blank_id", ["", "   "])
def test_fetch_link_rejects_blank_id_before_calling_sdk(blank_id):
    fake_client = FakeRazorpayClient()
    provider = RazorpayProvider(key_id="rzp_test_abc", key_secret="secret", client=fake_client)

    with pytest.raises(PaymentProviderError):
        provider.fetch_link(blank_id)

    assert fake_client.payment_link.fetch_calls == []


@pytest.mark.parametrize("bad_response", [{}, {"status": "paid"}, {"id": ""}, "unexpected", None])
def test_fetch_link_rejects_incomplete_response(bad_response):
    fake_client = FakeRazorpayClient(fetch_response=bad_response)
    provider = RazorpayProvider(key_id="rzp_test_abc", key_secret="secret", client=fake_client)

    with pytest.raises(PaymentProviderError):
        provider.fetch_link("plink_test_1")


@pytest.mark.parametrize(
    "sdk_error",
    [
        BadRequestError("secret-leak-check invalid fetch"),
        GatewayError("gateway down"),
        ServerError("server error"),
        requests.exceptions.Timeout("read timed out"),
        requests.exceptions.ConnectionError("dns failed"),
    ],
)
def test_fetch_link_translates_sdk_and_network_errors_without_leaking(sdk_error):
    fake_client = FakeRazorpayClient(error=sdk_error)
    provider = RazorpayProvider(key_id="rzp_test_abc", key_secret="secret", client=fake_client)

    with pytest.raises(PaymentProviderError) as exc_info:
        provider.fetch_link("plink_test_1")

    assert "secret-leak-check" not in str(exc_info.value)


def test_fetch_link_rejects_missing_credentials_and_live_keys(settings):
    settings.RAZORPAY_KEY_ID = ""
    settings.RAZORPAY_KEY_SECRET = ""
    with pytest.raises(PaymentProviderError):
        fetch_link("plink_test_1")

    live_provider = RazorpayProvider(key_id="rzp_live_123", key_secret="secret")
    with pytest.raises(PaymentProviderError):
        live_provider.fetch_link("plink_test_1")


def test_payment_provider_factory_delegates_module_helpers(settings):
    fake_client = FakeRazorpayClient()
    fake_provider = RazorpayProvider(key_id="rzp_test_abc", key_secret="secret", client=fake_client)
    settings.PAYMENT_PROVIDER_FACTORY = lambda: fake_provider

    assert get_payment_provider() is fake_provider
    assert create_link(
        amount_paise=1500,
        reference_id="sp-99",
        description="Snacks",
        callback_url="https://example.test/pay/return/99/",
    ) == ("plink_test_1", "https://rzp.io/i/test1")
    assert fetch_link("plink_test_1")["status"] == "paid"
    cancel_link("plink_test_1")

    assert len(fake_client.payment_link.create_calls) == 1
    assert fake_client.payment_link.fetch_calls == [("plink_test_1", {"timeout": 10})]
    assert fake_client.payment_link.cancel_calls == [("plink_test_1", {"timeout": 10})]
