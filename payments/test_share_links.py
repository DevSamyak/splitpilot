import hashlib
import hmac
import json
from datetime import datetime, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from razorpay.errors import GatewayError

from accounts.models import User
from chat.models import ActivityLog, Conversation, Message
from chat.services import create_group, get_or_create_direct_conversation, get_or_create_pilot_conversation, join_group
from expenses import clock
from expenses.models import Expense, ExpenseShare
from expenses.services import (
    InvalidExpenseState,
    NotExpensePayer,
    cancel_expense,
    create_expense,
    mark_share_paid,
    revert_share,
    waive_share,
)
from payments.providers import RazorpayProvider
from payments.services import PaymentLinkError, create_share_payment_link

IST = ZoneInfo("Asia/Kolkata")

pytestmark = pytest.mark.django_db

WEBHOOK_SECRET = "whsec_share_links_test_123"


def _qr_upload(name: str = "qr.png") -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (32, 32), color=(15, 118, 110)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


class RecordingPaymentLinkResource:
    def __init__(self, *, create_links=None, fetch_map=None, create_error=None, fetch_error=None, cancel_error=None):
        self.create_links = list(create_links or [])
        self.fetch_map = dict(fetch_map or {})
        self.create_error = create_error
        self.fetch_error = fetch_error
        self.cancel_error = cancel_error
        self.create_calls = []
        self.fetch_calls = []
        self.cancel_calls = []
        self._counter = 0

    def create(self, data, **kwargs):
        self.create_calls.append((data, kwargs))
        if self.create_error is not None:
            raise self.create_error
        if self.create_links:
            return self.create_links.pop(0)
        self._counter += 1
        return {
            "id": f"plink_rec_{self._counter}",
            "short_url": f"https://rzp.io/i/rec{self._counter}",
        }

    def fetch(self, link_id, **kwargs):
        self.fetch_calls.append((link_id, kwargs))
        if self.fetch_error is not None:
            raise self.fetch_error
        return self.fetch_map.get(link_id, {"id": link_id, "status": "created"})

    def cancel(self, link_id, **kwargs):
        self.cancel_calls.append((link_id, kwargs))
        if self.cancel_error is not None:
            raise self.cancel_error
        return {"id": link_id, "status": "cancelled"}


class RecordingRazorpayClient:
    def __init__(self, **kwargs):
        self.payment_link = RecordingPaymentLinkResource(**kwargs)


def _make_provider(**kwargs) -> tuple[RazorpayProvider, RecordingPaymentLinkResource]:
    client = RecordingRazorpayClient(**kwargs)
    provider = RazorpayProvider(key_id="rzp_test_abc", key_secret="secret", client=client)
    return provider, client.payment_link


def _sign(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _signed_paid_webhook(client, *, event_id: str, link_id: str, share: ExpenseShare):
    body = json.dumps(
        {
            "event": "payment_link.paid",
            "payload": {
                "payment_link": {
                    "entity": {
                        "id": link_id,
                        "reference_id": f"sp-{share.pk}",
                        "amount": share.amount_paise,
                        "amount_paid": share.amount_paise,
                        "currency": "INR",
                        "status": "paid",
                    }
                },
                "payment": {
                    "entity": {
                        "id": f"pay_{event_id}",
                        "amount": share.amount_paise,
                        "currency": "INR",
                        "status": "captured",
                    }
                },
            },
        }
    ).encode("utf-8")
    return client.post(
        reverse("razorpay_webhook"),
        data=body,
        content_type="application/json",
        headers={"X-Razorpay-Signature": _sign(body), "X-Razorpay-Event-Id": event_id},
        secure=True,
    )


@pytest.fixture(autouse=True)
def isolated_media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def demo_scenario(settings):
    settings.PUBLIC_BASE_URL = "https://splitpilot.test"
    settings.RAZORPAY_WEBHOOK_SECRET = WEBHOOK_SECRET

    aman_u = User.objects.create_user(username="aman", first_name="Aman")
    kabir_u = User.objects.create_user(username="kabir", first_name="Kabir")
    riya_u = User.objects.create_user(username="riya", first_name="Riya")
    meera_u = User.objects.create_user(username="meera", first_name="Meera")
    outsider_u = User.objects.create_user(username="outsider", first_name="Outsider")

    group = create_group(user=aman_u, name="Goa Trip", display_name="Aman", payment_mode="demo")
    aman = group.memberships.get(user=aman_u)
    kabir = join_group(user=kabir_u, token=group.invite_token, display_name="Kabir")
    riya = join_group(user=riya_u, token=group.invite_token, display_name="Riya")
    meera = join_group(user=meera_u, token=group.invite_token, display_name="Meera")

    expense = create_expense(
        group=group,
        payer=aman,
        title="Dinner",
        total_paise=50_100,
        due_at=timezone.now() + timedelta(days=2),
        participant_ids=[kabir.pk, riya.pk],
        split_mode="equal",
        qr_file=_qr_upload(),
    )
    share_k = expense.shares.get(member=kabir)
    share_r = expense.shares.get(member=riya)
    return {
        "group": group,
        "aman": aman,
        "kabir": kabir,
        "riya": riya,
        "meera": meera,
        "aman_u": aman_u,
        "kabir_u": kabir_u,
        "riya_u": riya_u,
        "meera_u": meera_u,
        "outsider_u": outsider_u,
        "expense": expense,
        "share_k": share_k,
        "share_r": share_r,
    }


def test_create_share_payment_link_stores_and_reuses_existing_unpaid_link(demo_scenario, settings):
    s = demo_scenario
    share_k = s["share_k"]
    provider, rec = _make_provider(
        create_links=[{"id": "plink_k_1", "short_url": "https://rzp.io/i/k1"}]
    )

    updated = create_share_payment_link(share=share_k, provider=provider)
    assert updated.razorpay_link_id == "plink_k_1"
    assert updated.razorpay_link_url == "https://rzp.io/i/k1"
    assert len(rec.create_calls) == 1
    payload = rec.create_calls[0][0]
    assert payload["amount"] == 16_700
    assert payload["reference_id"] == f"sp-{share_k.pk}"
    assert payload["description"] == "Dinner"
    assert payload["callback_url"] == f"https://splitpilot.test{reverse('share_pay_return', args=[share_k.pk])}"
    assert ActivityLog.objects.filter(group=s["group"], action="payment_link_created").count() == 1

    # Second call reuses existing unpaid link without creating a duplicate or writing another log.
    reused = create_share_payment_link(share=share_k, provider=provider)
    assert reused.razorpay_link_id == "plink_k_1"
    assert reused.razorpay_link_url == "https://rzp.io/i/k1"
    assert len(rec.create_calls) == 1
    assert ActivityLog.objects.filter(group=s["group"], action="payment_link_created").count() == 1

    # Missing PUBLIC_BASE_URL without fallback fails fast.
    settings.PUBLIC_BASE_URL = ""
    with pytest.raises(PaymentLinkError):
        create_share_payment_link(share=s["share_r"], provider=provider)

    # Cannot create links for non-pending shares or non-open expenses.
    settings.PUBLIC_BASE_URL = "https://splitpilot.test"
    mark_share_paid(share=s["share_r"], via=ExpenseShare.PaidVia.MANUAL, actor=s["aman"], payment_provider=provider)
    with pytest.raises(PaymentLinkError):
        create_share_payment_link(share=s["share_r"], provider=provider)


def test_real_group_never_creates_link_or_renders_razorpay_buttons(client, settings):
    settings.PUBLIC_BASE_URL = "https://splitpilot.test"
    aman_u = User.objects.create_user(username="real_aman", first_name="Aman")
    kabir_u = User.objects.create_user(username="real_kabir", first_name="Kabir")
    real_group = create_group(user=aman_u, name="Real Group", display_name="Aman", payment_mode="real")
    aman = real_group.memberships.get(user=aman_u)
    kabir = join_group(user=kabir_u, token=real_group.invite_token, display_name="Kabir")

    expense = create_expense(
        group=real_group,
        payer=aman,
        title="Groceries",
        total_paise=20_000,
        due_at=timezone.now() + timedelta(days=2),
        participant_ids=[kabir.pk],
        split_mode="equal",
        qr_file=_qr_upload(),
    )
    share = expense.shares.get(member=kabir)
    provider, rec = _make_provider()
    settings.PAYMENT_PROVIDER_FACTORY = lambda: provider

    with pytest.raises(PaymentLinkError):
        create_share_payment_link(share=share, provider=provider)
    assert rec.create_calls == []

    client.force_login(kabir_u)
    pay_resp = client.post(reverse("share_pay_razorpay", args=[real_group.pk, share.pk]), secure=True)
    check_resp = client.post(reverse("share_check_payment", args=[real_group.pk, share.pk]), secure=True)
    assert pay_resp.status_code == 400
    assert check_resp.status_code == 400
    assert rec.create_calls == []
    assert rec.fetch_calls == []

    dm = get_or_create_direct_conversation(user_a=aman_u, user_b=kabir_u)
    inbox = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    dash = client.get(reverse("expenses:dashboard", args=[real_group.pk]), secure=True)
    partial = client.get(reverse("expenses:dashboard_partial", args=[real_group.pk]), secure=True)
    for page in (inbox, dash, partial):
        assert page.status_code == 200
        assert "Pay with Razorpay" not in page.text
        assert "Check payment" not in page.text
        assert reverse("share_pay_razorpay", args=[real_group.pk, share.pk]) not in page.text
        assert reverse("share_check_payment", args=[real_group.pk, share.pk]) not in page.text


def test_payment_request_card_and_share_pay_razorpay_view(client, demo_scenario, settings):
    s = demo_scenario
    group = s["group"]
    share_k = s["share_k"]
    provider, rec = _make_provider(
        create_links=[{"id": "plink_card_1", "short_url": "https://rzp.io/i/card1"}]
    )
    settings.PAYMENT_PROVIDER_FACTORY = lambda: provider

    # Debtor sees active Razorpay button and Test Mode label on direct-chat payment_request card.
    client.force_login(s["kabir_u"])
    dm = get_or_create_direct_conversation(user_a=s["aman_u"], user_b=s["kabir_u"])
    inbox = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    assert inbox.status_code == 200
    pay_url = reverse("share_pay_razorpay", args=[group.pk, share_k.pk])
    assert f'action="{pay_url}"' in inbox.text
    assert "Pay with Razorpay (demo)" in inbox.text
    assert "Test Mode Payment Link" in inbox.text

    # Unauthorised members cannot trigger another member's payment link.
    client.force_login(s["riya_u"])
    assert client.post(pay_url, secure=True).status_code == 403
    client.force_login(s["outsider_u"])
    assert client.post(pay_url, secure=True).status_code == 404
    assert rec.create_calls == []

    # Debtor POST creates link and redirects to hosted Razorpay short_url.
    client.force_login(s["kabir_u"])
    resp = client.post(pay_url, secure=True)
    assert resp.status_code == 302
    assert resp.url == "https://rzp.io/i/card1"
    share_k.refresh_from_db()
    assert share_k.razorpay_link_id == "plink_card_1"
    assert share_k.razorpay_link_url == "https://rzp.io/i/card1"

    # Provider error redirects cleanly to dashboard with error message instead of 500.
    failing_provider, _ = _make_provider(create_error=GatewayError("razorpay timeout"))
    settings.PAYMENT_PROVIDER_FACTORY = lambda: failing_provider
    client.force_login(s["riya_u"])
    err_resp = client.post(reverse("share_pay_razorpay", args=[group.pk, s["share_r"].pk]), secure=True)
    assert err_resp.status_code == 302
    assert err_resp.url == reverse("expenses:dashboard", args=[group.pk])
    flashes = [m.message for m in get_messages(err_resp.wsgi_request)]
    assert any("could not" in msg.lower() or "unavailable" in msg.lower() or "try again" in msg.lower() for msg in flashes)
    s["share_r"].refresh_from_db()
    assert s["share_r"].razorpay_link_id == ""


def test_cancel_link_and_stale_webhook_protection_across_manual_pay_waive_cancel_and_revert(client, demo_scenario, settings):
    s = demo_scenario
    provider, rec = _make_provider(
        create_links=[
            {"id": "plink_manual_cancel", "short_url": "https://rzp.io/i/mc1"},
            {"id": "plink_waive_cancel", "short_url": "https://rzp.io/i/wc1"},
            {"id": "plink_revert_1", "short_url": "https://rzp.io/i/rv1"},
            {"id": "plink_exp_cancel", "short_url": "https://rzp.io/i/ec1"},
        ]
    )
    settings.PAYMENT_PROVIDER_FACTORY = lambda: provider

    # 1) Manual pay cancels active link and clears link fields; stale webhook cannot overwrite paid_via.
    share_k = create_share_payment_link(share=s["share_k"], provider=provider)
    mark_share_paid(share=share_k, via=ExpenseShare.PaidVia.MANUAL, actor=s["aman"], payment_provider=provider)
    share_k.refresh_from_db()
    assert share_k.razorpay_link_id == ""
    assert share_k.razorpay_link_url == ""
    assert rec.cancel_calls[-1][0] == "plink_manual_cancel"

    stale_manual = _signed_paid_webhook(client, event_id="evt_stale_manual", link_id="plink_manual_cancel", share=share_k)
    assert stale_manual.status_code == 200
    share_k.refresh_from_db()
    assert share_k.paid_via == ExpenseShare.PaidVia.MANUAL

    # 2) Non-payer cannot waive; payer waives remaining share -> cancels link, clears fields, settles expense; stale webhook rejected.
    share_r = create_share_payment_link(share=s["share_r"], provider=provider)
    with pytest.raises(NotExpensePayer):
        waive_share(share=share_r, actor=s["riya"], payment_provider=provider)

    waive_share(share=share_r, actor=s["aman"], payment_provider=provider)
    waive_share(share=share_r, actor=s["aman"], payment_provider=provider)  # idempotent
    share_r.refresh_from_db()
    s["expense"].refresh_from_db()
    assert share_r.status == ExpenseShare.Status.WAIVED
    assert share_r.razorpay_link_id == ""
    assert share_r.razorpay_link_url == ""
    assert s["expense"].status == Expense.Status.SETTLED
    assert [c[0] for c in rec.cancel_calls] == ["plink_manual_cancel", "plink_waive_cancel"]
    assert ActivityLog.objects.filter(group=s["group"], action="share_waived").count() == 1
    with pytest.raises(InvalidExpenseState):
        waive_share(share=share_k, actor=s["aman"], payment_provider=provider)

    stale_waive = _signed_paid_webhook(client, event_id="evt_stale_waive", link_id="plink_waive_cancel", share=share_r)
    assert stale_waive.status_code == 200
    share_r.refresh_from_db()
    assert share_r.status == ExpenseShare.Status.WAIVED

    # 3) Revert a Razorpay-paid share clears link fields WITHOUT calling cancel_link; replayed webhook cannot re-settle.
    revert_share(share=share_r, actor=s["aman"], payment_provider=provider)
    share_r = create_share_payment_link(share=share_r, provider=provider)
    assert share_r.razorpay_link_id == "plink_revert_1"
    paid_wh = _signed_paid_webhook(client, event_id="evt_paid_before_revert", link_id="plink_revert_1", share=share_r)
    assert paid_wh.status_code == 200
    share_r.refresh_from_db()
    assert share_r.status == ExpenseShare.Status.PAID

    cancel_count_before = len(rec.cancel_calls)
    revert_share(share=share_r, actor=s["aman"], payment_provider=provider)
    share_r.refresh_from_db()
    assert share_r.status == ExpenseShare.Status.PENDING
    assert share_r.razorpay_link_id == ""
    assert share_r.razorpay_link_url == ""
    assert len(rec.cancel_calls) == cancel_count_before

    replay_wh = _signed_paid_webhook(client, event_id="evt_replay_after_revert", link_id="plink_revert_1", share=share_r)
    assert replay_wh.status_code == 200
    share_r.refresh_from_db()
    assert share_r.status == ExpenseShare.Status.PENDING

    # 4) Cancel expense cancels active unpaid link (and clears fields even if provider cancel errors).
    share_r = create_share_payment_link(share=share_r, provider=provider)
    assert share_r.razorpay_link_id == "plink_exp_cancel"
    rec.cancel_error = GatewayError("temporary cancel error")
    cancel_expense(expense=s["expense"], actor=s["aman"], payment_provider=provider)
    share_r.refresh_from_db()
    s["expense"].refresh_from_db()
    assert s["expense"].status == Expense.Status.CANCELLED
    assert share_r.razorpay_link_id == ""
    assert share_r.razorpay_link_url == ""
    assert rec.cancel_calls[-1][0] == "plink_exp_cancel"

    stale_cancelled = _signed_paid_webhook(client, event_id="evt_stale_cancel", link_id="plink_exp_cancel", share=share_r)
    assert stale_cancelled.status_code == 200
    share_r.refresh_from_db()
    assert share_r.status == ExpenseShare.Status.PENDING


def test_return_and_check_payment_verify_server_side_and_ignore_forged_query_params(client, demo_scenario, settings):
    s = demo_scenario
    group = s["group"]
    share_k = s["share_k"]
    link_id = "plink_verify_1"

    fetch_map = {
        link_id: {
            "id": link_id,
            "reference_id": f"sp-{share_k.pk}",
            "amount": 16_700,
            "amount_paid": 0,
            "currency": "INR",
            "status": "created",
        }
    }
    provider, rec = _make_provider(
        create_links=[{"id": link_id, "short_url": "https://rzp.io/i/verify1"}],
        fetch_map=fetch_map,
    )
    settings.PAYMENT_PROVIDER_FACTORY = lambda: provider
    share_k = create_share_payment_link(share=share_k, provider=provider)

    return_url = reverse("share_pay_return", args=[share_k.pk])
    check_url = reverse("share_check_payment", args=[group.pk, share_k.pk])

    # Auth & isolation checks.
    assert "/login/" in client.get(return_url, secure=True).url
    assert "/login/" in client.post(check_url, secure=True).url

    for wrong_user in (s["aman_u"], s["riya_u"], s["outsider_u"]):
        client.force_login(wrong_user)
        assert client.get(return_url, secure=True).status_code == 404

    client.force_login(s["riya_u"])
    assert client.post(check_url, secure=True).status_code == 403
    client.force_login(s["outsider_u"])
    assert client.post(check_url, secure=True).status_code == 404

    # Forged callback query parameters MUST be ignored when provider reports unpaid.
    client.force_login(s["kabir_u"])
    forged_return = client.get(
        f"{return_url}?razorpay_payment_link_status=paid&razorpay_payment_id=pay_forged&razorpay_payment_link_id={link_id}",
        secure=True,
    )
    assert forged_return.status_code == 302
    assert forged_return.url == reverse("expenses:dashboard", args=[group.pk])
    share_k.refresh_from_db()
    assert share_k.status == ExpenseShare.Status.PENDING
    assert share_k.paid_via == ""
    payer_pilot = get_or_create_pilot_conversation(user=s["aman_u"])
    assert (
        Message.objects.filter(
            conversation=payer_pilot,
            kind=Message.Kind.PILOT,
            payload__event="share_paid",
        ).count()
        == 0
    )

    # Check payment when still unpaid leaves share pending and balances unchanged.
    check_unpaid = client.post(check_url, secure=True)
    assert check_unpaid.status_code == 302
    share_k.refresh_from_db()
    assert share_k.status == ExpenseShare.Status.PENDING

    # Provider error on fetch leaves share pending and redirects cleanly with warning.
    rec.fetch_error = GatewayError("fetch failed")
    err_check = client.post(check_url, secure=True)
    assert err_check.status_code == 302
    assert err_check.url == reverse("expenses:dashboard", args=[group.pk])
    share_k.refresh_from_db()
    assert share_k.status == ExpenseShare.Status.PENDING
    rec.fetch_error = None

    # Once provider reports paid, return URL (and payer's Check payment) settles once and notifies payer.
    rec.fetch_map[link_id] = {
        "id": link_id,
        "reference_id": f"sp-{share_k.pk}",
        "amount": 16_700,
        "amount_paid": 16_700,
        "currency": "INR",
        "status": "paid",
    }
    paid_return = client.get(return_url, secure=True)
    assert paid_return.status_code == 302
    assert paid_return.url == reverse("expenses:dashboard", args=[group.pk])

    share_k.refresh_from_db()
    assert share_k.status == ExpenseShare.Status.PAID
    assert share_k.paid_via == ExpenseShare.PaidVia.RAZORPAY
    assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 1
    payer_pilot = get_or_create_pilot_conversation(user=s["aman_u"])
    notices = list(
        Message.objects.filter(
            conversation=payer_pilot,
            kind=Message.Kind.PILOT,
            payload__event="share_paid",
        )
    )
    assert len(notices) == 1
    assert "Kabir paid ₹167 via Razorpay" in notices[0].text
    assert Message.objects.filter(conversation__kind=Conversation.Kind.GROUP, conversation__group=group).count() == 0

    # Payer clicking Check payment on already-paid share is allowed and idempotent (no duplicate notice).
    client.force_login(s["aman_u"])
    payer_check = client.post(check_url, secure=True)
    assert payer_check.status_code == 302
    assert (
        Message.objects.filter(
            conversation=payer_pilot,
            kind=Message.Kind.PILOT,
            payload__event="share_paid",
        ).count()
        == 1
    )


def test_dashboard_htmx_polling_updates_across_members_after_payment(client, demo_scenario, settings):
    s = demo_scenario
    group = s["group"]
    share_k = s["share_k"]
    share_r = s["share_r"]

    fetch_map = {
        "plink_poll_k": {
            "id": "plink_poll_k",
            "reference_id": f"sp-{share_k.pk}",
            "amount": 16_700,
            "amount_paid": 0,
            "currency": "INR",
            "status": "created",
        },
        "plink_poll_r": {
            "id": "plink_poll_r",
            "reference_id": f"sp-{share_r.pk}",
            "amount": 16_700,
            "amount_paid": 0,
            "currency": "INR",
            "status": "created",
        },
    }
    provider, _ = _make_provider(
        create_links=[
            {"id": "plink_poll_k", "short_url": "https://rzp.io/i/pk"},
            {"id": "plink_poll_r", "short_url": "https://rzp.io/i/pr"},
        ],
        fetch_map=fetch_map,
    )
    settings.PAYMENT_PROVIDER_FACTORY = lambda: provider
    share_k = create_share_payment_link(share=share_k, provider=provider)
    share_r = create_share_payment_link(share=share_r, provider=provider)

    partial_url = reverse("expenses:dashboard_partial", args=[group.pk])
    dash_url = reverse("expenses:dashboard", args=[group.pk])

    # Auth checks for dashboard_partial.
    assert "/login/" in client.get(partial_url, secure=True).url
    client.force_login(s["outsider_u"])
    assert client.get(partial_url, secure=True).status_code == 404

    # Full dashboard page wires HTMX polling outside #dashboard-messages.
    client.force_login(s["aman_u"])
    dash_page = client.get(dash_url, secure=True)
    assert dash_page.status_code == 200
    assert 'id="dashboard-messages"' in dash_page.text
    assert 'id="dashboard-content"' in dash_page.text
    assert f'hx-get="{partial_url}"' in dash_page.text
    assert 'hx-trigger="every 3s"' in dash_page.text

    # Before payment: Aman and Riya poll partial and see open totals and actions.
    aman_before = client.get(partial_url, HTTP_HX_REQUEST="true", secure=True)
    assert aman_before.status_code == 200
    assert "0 of 2 paid" in aman_before.text
    assert "Collected ₹0 of ₹334 owed" in aman_before.text
    assert reverse("share_check_payment", args=[group.pk, share_k.pk]) in aman_before.text

    client.force_login(s["riya_u"])
    riya_before = client.get(partial_url, HTTP_HX_REQUEST="true", secure=True)
    assert riya_before.status_code == 200
    assert "Your total pending share in this group:" in riya_before.text
    assert reverse("share_pay_razorpay", args=[group.pk, share_r.pk]) in riya_before.text
    assert reverse("share_pay_razorpay", args=[group.pk, share_k.pk]) not in riya_before.text

    # Kabir completes Razorpay payment and checks status.
    fetch_map["plink_poll_k"]["status"] = "paid"
    fetch_map["plink_poll_k"]["amount_paid"] = 16_700
    client.force_login(s["kabir_u"])
    client.post(reverse("share_check_payment", args=[group.pk, share_k.pk]), secure=True)

    # Next partial poll as Aman and Riya reflects updated badges, totals, progress, and actions.
    client.force_login(s["aman_u"])
    aman_mid = client.get(partial_url, HTTP_HX_REQUEST="true", secure=True)
    assert "1 of 2 paid" in aman_mid.text
    assert "Collected ₹167 of ₹334 owed" in aman_mid.text
    assert "via Razorpay" in aman_mid.text
    assert reverse("share_check_payment", args=[group.pk, share_k.pk]) not in aman_mid.text
    assert reverse("share_check_payment", args=[group.pk, share_r.pk]) in aman_mid.text

    client.force_login(s["riya_u"])
    riya_mid = client.get(partial_url, HTTP_HX_REQUEST="true", secure=True)
    assert "1 of 2 paid" in riya_mid.text
    assert "Collected ₹167 of ₹334 owed" in riya_mid.text
    assert reverse("share_pay_razorpay", args=[group.pk, share_r.pk]) in riya_mid.text

    # Riya also pays -> partial poll shows Settled and clears pending share banner.
    fetch_map["plink_poll_r"]["status"] = "paid"
    fetch_map["plink_poll_r"]["amount_paid"] = 16_700
    client.post(reverse("share_check_payment", args=[group.pk, share_r.pk]), secure=True)

    riya_after = client.get(partial_url, HTTP_HX_REQUEST="true", secure=True)
    assert "2 of 2 paid" in riya_after.text
    assert "Collected ₹334 of ₹334 owed" in riya_after.text
    assert "Settled" in riya_after.text
    assert "Your total pending share in this group:" not in riya_after.text
    assert "Pay with Razorpay" not in riya_after.text
    assert "Check payment" not in riya_after.text
