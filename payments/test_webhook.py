import hashlib
import hmac
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.contrib import admin
from django.db import connections
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from chat.models import ActivityLog, Conversation, Message
from chat.services import create_group, get_or_create_pilot_conversation, join_group
from expenses.models import Expense, ExpenseShare
from expenses.services import create_expense, mark_share_paid
from payments.models import WebhookEvent
from payments.providers import RazorpayProvider
from payments.services import create_share_payment_link, record_webhook_event, sync_share_payment_status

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


class _WebhookFakePaymentLinkResource:
    def __init__(self, *, create_response=None, fetch_response=None):
        self.create_response = create_response or {"id": "plink_test_1", "short_url": "https://rzp.io/i/test1"}
        self.fetch_response = fetch_response
        self.cancel_calls = []

    def create(self, data, **kwargs):
        return self.create_response

    def fetch(self, link_id, **kwargs):
        return self.fetch_response

    def cancel(self, link_id, **kwargs):
        self.cancel_calls.append(link_id)
        return {"id": link_id, "status": "cancelled"}


class _WebhookFakeClient:
    def __init__(self, *, create_response=None, fetch_response=None):
        self.payment_link = _WebhookFakePaymentLinkResource(
            create_response=create_response,
            fetch_response=fetch_response,
        )


def _fake_provider(*, link_id="plink_test_1", short_url="https://rzp.io/i/test1", fetch_response=None):
    return RazorpayProvider(
        key_id="rzp_test_abc",
        key_secret="secret",
        client=_WebhookFakeClient(
            create_response={"id": link_id, "short_url": short_url},
            fetch_response=fetch_response,
        ),
    )


def _payment_link_paid_body(
    *,
    event: str = "payment_link.paid",
    link_id: str,
    reference_id: str,
    amount: int,
    amount_paid: int | None = None,
    link_status: str = "paid",
    link_currency: str = "INR",
    payment_amount: int | None = None,
    payment_currency: str = "INR",
    payment_status: str | None = "captured",
    include_amount_paid: bool = True,
    include_payment: bool = True,
) -> bytes:
    link_entity: dict = {
        "id": link_id,
        "reference_id": reference_id,
        "amount": amount,
        "currency": link_currency,
        "status": link_status,
    }
    if include_amount_paid:
        link_entity["amount_paid"] = amount if amount_paid is None else amount_paid

    payload_inner: dict = {"payment_link": {"entity": link_entity}}
    if include_payment:
        payment_entity: dict = {
            "id": "pay_test_999",
            "amount": amount if payment_amount is None else payment_amount,
            "currency": payment_currency,
        }
        if payment_status is not None:
            payment_entity["status"] = payment_status
        payload_inner["payment"] = {"entity": payment_entity}

    return json.dumps({"event": event, "payload": payload_inner}).encode("utf-8")


def _post_signed_webhook(client: Client, *, body: bytes, event_id: str):
    return client.post(
        reverse("razorpay_webhook"),
        data=body,
        content_type="application/json",
        headers={
            "X-Razorpay-Signature": _sign(body),
            "X-Razorpay-Event-Id": event_id,
        },
        secure=True,
    )


def _setup_demo_expense(
    *,
    suffix: str = "",
    payment_mode: str = "demo",
    kabir_paise: int = 16_700,
    riya_paise: int = 16_700,
):
    aman_u = User.objects.create_user(username=f"aman{suffix}", first_name="Aman")
    kabir_u = User.objects.create_user(username=f"kabir{suffix}", first_name="Kabir")
    riya_u = User.objects.create_user(username=f"riya{suffix}", first_name="Riya")
    group = create_group(user=aman_u, name=f"Goa Trip{suffix}", display_name="Aman", payment_mode=payment_mode)
    aman = group.memberships.get(user=aman_u)
    kabir = join_group(user=kabir_u, token=group.invite_token, display_name="Kabir")
    riya = join_group(user=riya_u, token=group.invite_token, display_name="Riya")
    expense = create_expense(
        group=group,
        payer=aman,
        title="Dinner",
        total_paise=kabir_paise + riya_paise + 16_700,
        due_at=timezone.now() + timedelta(days=2),
        participant_ids=[kabir.pk, riya.pk],
        split_mode="custom",
        payer_share_paise=16_700,
        custom_amounts={kabir.pk: kabir_paise, riya.pk: riya_paise},
    )
    share_k = expense.shares.get(member=kabir)
    share_r = expense.shares.get(member=riya)
    return group, aman, kabir, riya, expense, share_k, share_r


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET, PUBLIC_BASE_URL="https://splitpilot.test")
def test_payment_link_paid_webhook_settles_share_expense_and_notifies_payer(client):
    group, aman, kabir, riya, expense, share_k, share_r = _setup_demo_expense(suffix="_happy")
    share_k = create_share_payment_link(
        share=share_k,
        provider=_fake_provider(link_id="plink_kabir_1", short_url="https://rzp.io/i/kabir1"),
    )
    share_r = create_share_payment_link(
        share=share_r,
        provider=_fake_provider(link_id="plink_riya_1", short_url="https://rzp.io/i/riya1"),
    )

    body_k = _payment_link_paid_body(
        link_id="plink_kabir_1",
        reference_id=f"sp-{share_k.pk}",
        amount=16_700,
    )
    resp_k = _post_signed_webhook(client, body=body_k, event_id="evt_paid_kabir")
    assert resp_k.status_code == 200

    share_k.refresh_from_db()
    expense.refresh_from_db()
    event_k = WebhookEvent.objects.get(provider_event_id="evt_paid_kabir")
    assert event_k.processed_at is not None
    assert share_k.status == ExpenseShare.Status.PAID
    assert share_k.paid_via == ExpenseShare.PaidVia.RAZORPAY
    assert share_k.paid_at is not None
    assert expense.status == Expense.Status.OPEN

    assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 1
    assert ActivityLog.objects.filter(group=group, action="expense_settled").count() == 0

    payer_pilot = get_or_create_pilot_conversation(user=aman.user)
    payer_notices = list(
        Message.objects.filter(
            conversation=payer_pilot,
            kind=Message.Kind.PILOT,
            payload__event="share_paid",
        ).order_by("pk")
    )
    assert len(payer_notices) == 1
    assert "Kabir paid ₹167 via Razorpay" in payer_notices[0].text
    assert "Dinner" in payer_notices[0].text
    assert Message.objects.filter(conversation__kind=Conversation.Kind.GROUP, conversation__group=group).count() == 0
    riya_pilot = get_or_create_pilot_conversation(user=riya.user)
    assert Message.objects.filter(conversation=riya_pilot, kind=Message.Kind.PILOT).count() == 0

    # Paying the last remaining share settles the expense.
    body_r = _payment_link_paid_body(
        link_id="plink_riya_1",
        reference_id=f"sp-{share_r.pk}",
        amount=16_700,
    )
    resp_r = _post_signed_webhook(client, body=body_r, event_id="evt_paid_riya")
    assert resp_r.status_code == 200

    expense.refresh_from_db()
    assert expense.status == Expense.Status.SETTLED
    assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 2
    assert ActivityLog.objects.filter(group=group, action="expense_settled").count() == 1
    assert (
        Message.objects.filter(
            conversation=payer_pilot,
            kind=Message.Kind.PILOT,
            payload__event="share_paid",
        ).count()
        == 2
    )
    assert (
        Message.objects.filter(
            conversation=payer_pilot,
            kind=Message.Kind.PILOT,
            payload__event="expense_settled",
        ).count()
        == 1
    )


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET, PUBLIC_BASE_URL="https://splitpilot.test")
def test_duplicate_payment_link_paid_delivery_is_idempotent(client):
    group, aman, _kabir, _riya, _expense, share_k, _share_r = _setup_demo_expense(suffix="_dup")
    share_k = create_share_payment_link(
        share=share_k,
        provider=_fake_provider(link_id="plink_dup_1", short_url="https://rzp.io/i/dup1"),
    )
    body = _payment_link_paid_body(
        link_id="plink_dup_1",
        reference_id=f"sp-{share_k.pk}",
        amount=16_700,
    )

    first = _post_signed_webhook(client, body=body, event_id="evt_dup_paid")
    share_k.refresh_from_db()
    first_paid_at = share_k.paid_at

    second = _post_signed_webhook(client, body=body, event_id="evt_dup_paid")
    share_k.refresh_from_db()

    assert first.status_code == 200
    assert second.status_code == 200
    assert WebhookEvent.objects.filter(provider_event_id="evt_dup_paid").count() == 1
    assert share_k.paid_at == first_paid_at
    assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 1
    payer_pilot = get_or_create_pilot_conversation(user=aman.user)
    assert (
        Message.objects.filter(
            conversation=payer_pilot,
            kind=Message.Kind.PILOT,
            payload__event="share_paid",
        ).count()
        == 1
    )


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET, PUBLIC_BASE_URL="https://splitpilot.test")
def test_payment_link_paid_retries_unfinished_work_on_duplicate_delivery(client, monkeypatch):
    group, aman, _kabir, _riya, _expense, share_k, _share_r = _setup_demo_expense(suffix="_retry")
    share_k = create_share_payment_link(
        share=share_k,
        provider=_fake_provider(link_id="plink_retry_1", short_url="https://rzp.io/i/retry1"),
    )
    body = _payment_link_paid_body(
        link_id="plink_retry_1",
        reference_id=f"sp-{share_k.pk}",
        amount=16_700,
    )

    import expenses.notify as notify_mod

    real_post_pilot = notify_mod.post_pilot_card

    def failing_post_pilot(**kwargs):
        raise RuntimeError("Simulated notification failure")

    monkeypatch.setattr(notify_mod, "post_pilot_card", failing_post_pilot)
    first = _post_signed_webhook(client, body=body, event_id="evt_retry_1")
    assert first.status_code == 500

    event = WebhookEvent.objects.get(provider_event_id="evt_retry_1")
    share_k.refresh_from_db()
    payer_pilot = get_or_create_pilot_conversation(user=aman.user)
    assert event.processed_at is None
    assert share_k.status == ExpenseShare.Status.PENDING
    assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 0
    assert (
        Message.objects.filter(
            conversation=payer_pilot,
            kind=Message.Kind.PILOT,
            payload__event="share_paid",
        ).count()
        == 0
    )

    monkeypatch.setattr(notify_mod, "post_pilot_card", real_post_pilot)
    second = _post_signed_webhook(client, body=body, event_id="evt_retry_1")
    assert second.status_code == 200

    event.refresh_from_db()
    share_k.refresh_from_db()
    assert event.processed_at is not None
    assert share_k.status == ExpenseShare.Status.PAID
    assert share_k.paid_via == ExpenseShare.PaidVia.RAZORPAY
    assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 1
    assert (
        Message.objects.filter(
            conversation=payer_pilot,
            kind=Message.Kind.PILOT,
            payload__event="share_paid",
        ).count()
        == 1
    )


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET, PUBLIC_BASE_URL="https://splitpilot.test")
@pytest.mark.parametrize(
    "case",
    [
        "wrong_link_amount",
        "wrong_amount_paid",
        "null_amount_paid",
        "wrong_payment_amount",
        "non_inr_link_currency",
        "non_inr_payment_currency",
        "unpaid_link_status",
        "failed_payment_status",
        "unknown_link_id",
        "mismatched_reference_id",
        "wrong_event_type",
    ],
)
def test_payment_link_paid_rejects_mismatched_or_invalid_payloads(client, case):
    group, aman, _kabir, _riya, _expense, share_k, share_r = _setup_demo_expense(suffix=f"_{case}")
    share_k = create_share_payment_link(
        share=share_k,
        provider=_fake_provider(link_id="plink_guard_1", short_url="https://rzp.io/i/guard1"),
    )

    overrides: dict = {
        "link_id": "plink_guard_1",
        "reference_id": f"sp-{share_k.pk}",
        "amount": 16_700,
    }
    if case == "wrong_link_amount":
        overrides["amount"] = 16_600
        overrides["amount_paid"] = 16_600
        overrides["payment_amount"] = 16_600
    elif case == "wrong_amount_paid":
        overrides["amount_paid"] = 10_000
    elif case == "null_amount_paid":
        overrides["include_amount_paid"] = False
    elif case == "wrong_payment_amount":
        overrides["payment_amount"] = 10_000
    elif case == "non_inr_link_currency":
        overrides["link_currency"] = "USD"
    elif case == "non_inr_payment_currency":
        overrides["payment_currency"] = "USD"
    elif case == "unpaid_link_status":
        overrides["link_status"] = "created"
    elif case == "failed_payment_status":
        overrides["payment_status"] = "failed"
    elif case == "unknown_link_id":
        overrides["link_id"] = "plink_unknown_999"
    elif case == "mismatched_reference_id":
        overrides["reference_id"] = f"sp-{share_r.pk}"
    elif case == "wrong_event_type":
        overrides["event"] = "payment_link.partially_paid"

    raw_body = _payment_link_paid_body(**overrides)
    if case == "null_amount_paid":
        parsed = json.loads(raw_body.decode("utf-8"))
        parsed["payload"]["payment_link"]["entity"]["amount_paid"] = None
        raw_body = json.dumps(parsed).encode("utf-8")

    resp = _post_signed_webhook(client, body=raw_body, event_id=f"evt_reject_{case}")
    assert resp.status_code == 200

    event = WebhookEvent.objects.get(provider_event_id=f"evt_reject_{case}")
    share_k.refresh_from_db()
    assert event.processed_at is None
    assert share_k.status == ExpenseShare.Status.PENDING
    assert share_k.paid_via == ""
    assert share_k.paid_at is None
    assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 0
    payer_pilot = get_or_create_pilot_conversation(user=aman.user)
    assert (
        Message.objects.filter(
            conversation=payer_pilot,
            kind=Message.Kind.PILOT,
            payload__event="share_paid",
        ).count()
        == 0
    )


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET, PUBLIC_BASE_URL="https://splitpilot.test")
@pytest.mark.parametrize("block_reason", ["real_group", "cancelled_expense", "waived_share", "manual_paid_share"])
def test_payment_link_paid_rejects_blocked_domain_states(client, block_reason):
    payment_mode = "real" if block_reason == "real_group" else "demo"
    group, aman, _kabir, _riya, expense, share_k, _share_r = _setup_demo_expense(
        suffix=f"_{block_reason}",
        payment_mode=payment_mode,
    )
    if block_reason == "real_group":
        ExpenseShare.objects.filter(pk=share_k.pk).update(
            razorpay_link_id="plink_real_leak",
            razorpay_link_url="https://rzp.io/i/realleak",
        )
        share_k.refresh_from_db()
    else:
        share_k = create_share_payment_link(
            share=share_k,
            provider=_fake_provider(link_id=f"plink_{block_reason}", short_url=f"https://rzp.io/i/{block_reason}"),
        )

    if block_reason == "cancelled_expense":
        Expense.objects.filter(pk=expense.pk).update(status=Expense.Status.CANCELLED)
    elif block_reason == "waived_share":
        ExpenseShare.objects.filter(pk=share_k.pk).update(status=ExpenseShare.Status.WAIVED)
    elif block_reason == "manual_paid_share":
        mark_share_paid(share=share_k, via=ExpenseShare.PaidVia.MANUAL, actor=aman)

    share_k.refresh_from_db()
    manual_paid_at = share_k.paid_at

    body = _payment_link_paid_body(
        link_id=share_k.razorpay_link_id or "plink_missing",
        reference_id=f"sp-{share_k.pk}",
        amount=16_700,
    )
    resp = _post_signed_webhook(client, body=body, event_id=f"evt_block_{block_reason}")
    assert resp.status_code == 200

    event = WebhookEvent.objects.get(provider_event_id=f"evt_block_{block_reason}")
    share_k.refresh_from_db()
    assert event.processed_at is None
    if block_reason == "manual_paid_share":
        assert share_k.status == ExpenseShare.Status.PAID
        assert share_k.paid_via == ExpenseShare.PaidVia.MANUAL
        assert share_k.paid_at == manual_paid_at
        assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 1
    else:
        assert share_k.status != ExpenseShare.Status.PAID
        assert share_k.paid_via == ""
        assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 0
    payer_pilot = get_or_create_pilot_conversation(user=aman.user)
    assert (
        Message.objects.filter(
            conversation=payer_pilot,
            kind=Message.Kind.PILOT,
            payload__event="share_paid",
        ).count()
        == 0
    )


@pytest.mark.django_db(transaction=True)
def test_concurrent_webhook_and_server_fetch_produce_single_settlement(settings):
    settings.RAZORPAY_WEBHOOK_SECRET = WEBHOOK_SECRET
    settings.PUBLIC_BASE_URL = "https://splitpilot.test"

    group, aman, _kabir, _riya, _expense, share_k, _share_r = _setup_demo_expense(suffix="_concurrent")
    link_id = "plink_concurrent_1"
    provider = _fake_provider(
        link_id=link_id,
        short_url="https://rzp.io/i/conc1",
        fetch_response={
            "id": link_id,
            "reference_id": f"sp-{share_k.pk}",
            "amount": 16_700,
            "amount_paid": 16_700,
            "currency": "INR",
            "status": "paid",
            "short_url": "https://rzp.io/i/conc1",
        },
    )
    settings.PAYMENT_PROVIDER_FACTORY = lambda: provider
    share_k = create_share_payment_link(share=share_k, provider=provider)
    body = _payment_link_paid_body(link_id=link_id, reference_id=f"sp-{share_k.pk}", amount=16_700)

    start = Barrier(2)

    def run_webhook():
        try:
            start.wait(timeout=10)
            return _post_signed_webhook(Client(), body=body, event_id="evt_concurrent_1").status_code
        finally:
            connections.close_all()

    def run_fetch():
        try:
            start.wait(timeout=10)
            return sync_share_payment_status(share=share_k, provider=provider).status
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_wh = pool.submit(run_webhook)
        f_fetch = pool.submit(run_fetch)
        assert f_wh.result(timeout=15) == 200
        assert f_fetch.result(timeout=15) == ExpenseShare.Status.PAID

    share_k.refresh_from_db()
    assert share_k.status == ExpenseShare.Status.PAID
    assert share_k.paid_via == ExpenseShare.PaidVia.RAZORPAY
    assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 1
    payer_pilot = get_or_create_pilot_conversation(user=aman.user)
    assert (
        Message.objects.filter(
            conversation=payer_pilot,
            kind=Message.Kind.PILOT,
            payload__event="share_paid",
        ).count()
        == 1
    )
