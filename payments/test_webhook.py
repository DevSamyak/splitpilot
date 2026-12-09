import hashlib
import hmac
import json
import logging

import pytest
from django.contrib import admin
from django.test import Client, override_settings
from django.urls import reverse

from accounts.models import User
from payments.models import WebhookEvent
from payments.services import record_webhook_event

pytestmark = pytest.mark.django_db

WEBHOOK_SECRET = "whsec_test_secret_12345"


def _sign(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _sample_body(event_name: str = "payment_link.paid", amount: int = 1000) -> bytes:
    payload = {
        "event": event_name,
        "payload": {
            "payment_link": {"entity": {"id": "plink_test_123", "amount": amount}},
            "payment": {"entity": {"id": "pay_test_456", "amount": amount, "currency": "INR"}},
        },
    }
    return json.dumps(payload).encode("utf-8")


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
def test_valid_webhook_stores_event_and_skips_csrf(caplog):
    body = _sample_body()
    signature = _sign(body)
    csrf_client = Client(enforce_csrf_checks=True)

    with caplog.at_level(logging.INFO, logger="payments.views"):
        response = csrf_client.post(
            reverse("razorpay_webhook"),
            data=body,
            content_type="application/json",
            headers={
                "X-Razorpay-Signature": signature,
                "X-Razorpay-Event-Id": "evt_001",
            },
            secure=True,
        )

    assert response.status_code == 200
    event = WebhookEvent.objects.get()
    assert event.provider_event_id == "evt_001"
    assert event.event_type == "payment_link.paid"
    assert event.payload == json.loads(body.decode("utf-8"))
    assert event.processed_at is None
    assert WEBHOOK_SECRET not in caplog.text
    assert signature not in caplog.text


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
def test_duplicate_event_id_returns_200_and_stores_one_row(client):
    first_body = _sample_body(amount=1000)
    second_body = _sample_body(amount=2500)

    first_response = client.post(
        reverse("razorpay_webhook"),
        data=first_body,
        content_type="application/json",
        headers={
            "X-Razorpay-Signature": _sign(first_body),
            "x-razorpay-event-id": "evt_dup_1",
        },
        secure=True,
    )
    second_response = client.post(
        reverse("razorpay_webhook"),
        data=second_body,
        content_type="application/json",
        headers={
            "X-Razorpay-Signature": _sign(second_body),
            "x-razorpay-event-id": "evt_dup_1",
        },
        secure=True,
    )

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert WebhookEvent.objects.count() == 1
    assert WebhookEvent.objects.get().payload["payload"]["payment"]["entity"]["amount"] == 1000


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
def test_bad_signature_returns_400_and_stores_nothing(client):
    body = _sample_body()

    response = client.post(
        reverse("razorpay_webhook"),
        data=body,
        content_type="application/json",
        headers={
            "X-Razorpay-Signature": "0" * 64,
            "X-Razorpay-Event-Id": "evt_bad_sig",
        },
        secure=True,
    )

    assert response.status_code == 400
    assert WebhookEvent.objects.count() == 0


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
def test_missing_signature_returns_400_and_stores_nothing(client):
    body = _sample_body()

    response = client.post(
        reverse("razorpay_webhook"),
        data=body,
        content_type="application/json",
        headers={"X-Razorpay-Event-Id": "evt_missing_sig"},
        secure=True,
    )

    assert response.status_code == 400
    assert WebhookEvent.objects.count() == 0


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
@pytest.mark.parametrize("event_id", [None, "", "   ", "e" * 101])
def test_missing_or_oversized_event_id_returns_400_and_stores_nothing(client, event_id):
    body = _sample_body()
    headers = {"X-Razorpay-Signature": _sign(body)}
    if event_id is not None:
        headers["X-Razorpay-Event-Id"] = event_id

    response = client.post(
        reverse("razorpay_webhook"),
        data=body,
        content_type="application/json",
        headers=headers,
        secure=True,
    )

    assert response.status_code == 400
    assert WebhookEvent.objects.count() == 0


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
@pytest.mark.parametrize(
    "raw_body",
    [
        b"{not-valid-json",
        b"[1, 2, 3]",
        b'{"amount": NaN}',
        b"\xff\xfe\xfd",
    ],
)
def test_invalid_body_or_json_with_valid_signature_returns_400(client, raw_body):
    # Sign the UTF-8 string when valid UTF-8; non-UTF-8 fails decoding before signature check.
    signature = _sign(raw_body) if raw_body != b"\xff\xfe\xfd" else "ignored"

    response = client.post(
        reverse("razorpay_webhook"),
        data=raw_body,
        content_type="application/json",
        headers={
            "X-Razorpay-Signature": signature,
            "X-Razorpay-Event-Id": "evt_bad_json",
        },
        secure=True,
    )

    assert response.status_code == 400
    assert WebhookEvent.objects.count() == 0


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
def test_get_method_returns_405(client):
    response = client.get(reverse("razorpay_webhook"), secure=True)

    assert response.status_code == 405


@override_settings(RAZORPAY_WEBHOOK_SECRET="")
def test_missing_webhook_secret_returns_500_and_stores_nothing(client):
    body = _sample_body()

    response = client.post(
        reverse("razorpay_webhook"),
        data=body,
        content_type="application/json",
        headers={
            "X-Razorpay-Signature": _sign(body),
            "X-Razorpay-Event-Id": "evt_no_secret",
        },
        secure=True,
    )

    assert response.status_code == 500
    assert WebhookEvent.objects.count() == 0


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
def test_missing_event_name_defaults_to_unknown(client):
    body = json.dumps({"payload": {}}).encode("utf-8")

    response = client.post(
        reverse("razorpay_webhook"),
        data=body,
        content_type="application/json",
        headers={
            "X-Razorpay-Signature": _sign(body),
            "X-Razorpay-Event-Id": "evt_no_name",
        },
        secure=True,
    )

    assert response.status_code == 200
    assert WebhookEvent.objects.get().event_type == "unknown"


def test_record_webhook_event_returns_created_flag():
    first_event, created_first = record_webhook_event(
        event_id="evt_svc_1",
        event_type="payment_link.paid",
        payload={"ok": True},
    )
    second_event, created_second = record_webhook_event(
        event_id="evt_svc_1",
        event_type="payment_link.paid",
        payload={"ok": False},
    )

    assert created_first is True
    assert created_second is False
    assert first_event.pk == second_event.pk
    assert second_event.payload == {"ok": True}


def test_webhook_event_admin_is_read_only(client):
    superuser = User.objects.create_superuser(username="ops_admin", password="StrongPassword123!")
    event = WebhookEvent.objects.create(
        provider_event_id="evt_admin_1",
        event_type="payment_link.paid",
        payload={"id": "plink_1"},
    )
    model_admin = admin.site._registry[WebhookEvent]

    client.force_login(superuser)
    changelist = client.get(reverse("admin:payments_webhookevent_changelist"), secure=True)
    change_page = client.get(reverse("admin:payments_webhookevent_change", args=[event.pk]), secure=True)
    add_page = client.get(reverse("admin:payments_webhookevent_add"), secure=True)
    delete_page = client.get(reverse("admin:payments_webhookevent_delete", args=[event.pk]), secure=True)

    assert changelist.status_code == 200
    assert "evt_admin_1" in changelist.text
    assert change_page.status_code == 200
    assert add_page.status_code == 403
    assert delete_page.status_code == 403
    assert model_admin.has_add_permission(changelist.wsgi_request) is False
    assert model_admin.has_change_permission(changelist.wsgi_request, event) is False
    assert model_admin.has_delete_permission(changelist.wsgi_request, event) is False
