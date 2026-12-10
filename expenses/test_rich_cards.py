from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
import pytest

from accounts.models import User
from chat.models import Conversation, Message
from chat.services import (
    create_group,
    get_or_create_direct_conversation,
    get_or_create_pilot_conversation,
    join_group,
    post_pilot_card,
    update_upi_id,
)
from expenses import clock
from expenses.models import ExpenseShare
from expenses.services import create_expense, mark_share_paid

IST = ZoneInfo("Asia/Kolkata")

pytestmark = pytest.mark.django_db


def _img_file(name="qr.png"):
    buf = BytesIO()
    Image.new("RGB", (24, 24), color=(15, 118, 110)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


def test_rich_payment_cards_render_live_db_state_and_viewer_actions(client, monkeypatch):
    monkeypatch.setattr(clock.timezone, "now", lambda: datetime(2026, 12, 11, 12, 0, tzinfo=IST))
    payer_u = User.objects.create_user(username="rc_payer", first_name="Riya")
    debtor_u = User.objects.create_user(username="rc_debtor", first_name="Kabir")

    group = create_group(user=payer_u, name="Goa Trip", display_name="Riya", payment_mode="demo")
    payer_m = group.memberships.get(user=payer_u)
    update_upi_id(member=payer_m, upi_id="riya@upi")
    debtor_m = join_group(user=debtor_u, token=group.invite_token, display_name="Kabir")

    expense = create_expense(
        group=group,
        payer=payer_m,
        title="Dinner",
        total_paise=30_000,
        due_at=datetime(2026, 12, 11, 18, 0, tzinfo=IST),
        participant_ids=[debtor_m.pk],
        split_mode="equal",
        qr_file=_img_file(),
    )
    share = expense.shares.get(member=debtor_m)
    dm = get_or_create_direct_conversation(user_a=payer_u, user_b=debtor_u)

    # Even if a message payload has tampered fields, rendered values come strictly from DB share.
    req_msg = Message.objects.filter(conversation=dm, kind=Message.Kind.PAYMENT_REQUEST).get()
    req_msg.payload = {"expense_id": expense.pk, "share_id": share.pk, "amount_paise": 999_900, "status": "paid"}
    req_msg.save(update_fields=["payload"])

    # Debtor view: sees ₹150 (not tampered amount), countdown active, QR lightbox, Copy UPI ID, Razorpay demo.
    client.force_login(debtor_u)
    debtor_page = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    assert debtor_page.status_code == 200
    assert "₹150" in debtor_page.text
    assert "₹9,999" not in debtor_page.text
    assert 'data-countdown-stopped="0"' in debtor_page.text
    assert 'data-lightbox-src="' in debtor_page.text
    assert 'data-copy-text="riya@upi"' in debtor_page.text
    assert "Pay with Razorpay (demo)" in debtor_page.text
    assert "js/countdown.js" in debtor_page.text
    assert "js/confetti.js" in debtor_page.text

    # Payer view: sees Requested from Kabir + Remind now, not Pay with Razorpay.
    client.force_login(payer_u)
    payer_page = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    assert payer_page.status_code == 200
    assert "Requested from" in payer_page.text
    assert "Remind now" in payer_page.text
    assert "Pay with Razorpay (demo)" not in payer_page.text

    # Overdue check at 19:00 IST.
    monkeypatch.setattr(clock.timezone, "now", lambda: datetime(2026, 12, 11, 19, 0, tzinfo=IST))
    post_pilot_card(
        conversation=dm,
        kind=Message.Kind.REMINDER,
        text="Kabir, your ₹150 Dinner share is due to Riya.",
        payload={"expense_id": expense.pk, "share_id": share.pk},
        dedupe_key=f"rem:{share.pk}:test",
    )
    client.force_login(debtor_u)
    overdue_page = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    assert "Overdue" in overdue_page.text
    assert "share is due to Riya at 18:00 IST." in overdue_page.text

    # Mark share awaiting review -> debtor sees shimmer waiting state.
    ExpenseShare.objects.filter(pk=share.pk).update(status=ExpenseShare.Status.AWAITING_REVIEW)
    review_page = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    assert "Waiting for Riya to confirm your payment" in review_page.text

    # Revert back to pending and mark paid -> confetti key + countdown stopped + Paid ✓.
    ExpenseShare.objects.filter(pk=share.pk).update(status=ExpenseShare.Status.PENDING)
    mark_share_paid(share=share, via=ExpenseShare.PaidVia.MANUAL, actor=payer_m)
    paid_page = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    assert "Paid ✓" in paid_page.text
    assert 'data-countdown-stopped="1"' in paid_page.text
    assert 'data-confetti-key="' in paid_page.text
    assert "Pay with Razorpay (demo)" not in paid_page.text


def test_pilot_filters_all_settled_card_and_dashboard_kebab(client, monkeypatch):
    monkeypatch.setattr(clock.timezone, "now", lambda: datetime(2026, 12, 11, 12, 0, tzinfo=IST))
    payer_u = User.objects.create_user(username="pd_payer", first_name="Riya")
    debtor_u = User.objects.create_user(username="pd_debtor", first_name="Aman")

    group = create_group(user=payer_u, name="Flat 4B", display_name="Riya", payment_mode="demo")
    payer_m = group.memberships.get(user=payer_u)
    debtor_m = join_group(user=debtor_u, token=group.invite_token, display_name="Aman")

    expense = create_expense(
        group=group,
        payer=payer_m,
        title="Electricity bill",
        total_paise=20_000,
        due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
        participant_ids=[debtor_m.pk],
        split_mode="equal",
        qr_file=_img_file(),
    )
    share = expense.shares.get(member=debtor_m)

    # Payer checks dashboard: sees kebab action menu + Cancel expense.
    client.force_login(payer_u)
    dash_payer = client.get(reverse("expenses:dashboard", args=[group.pk]), secure=True)
    assert dash_payer.status_code == 200
    assert 'id="dashboard-skeleton"' in dash_payer.text
    assert "More actions for Aman" in dash_payer.text
    assert "Cancel expense" in dash_payer.text

    # Debtor checks dashboard: does NOT see Cancel expense.
    client.force_login(debtor_u)
    dash_debtor = client.get(reverse("expenses:dashboard", args=[group.pk]), secure=True)
    assert dash_debtor.status_code == 200
    assert "Cancel expense" not in dash_debtor.text

    # Settling share via Screenshot creates "Everyone paid" settled card on payer's Pilot thread.
    mark_share_paid(share=share, via=ExpenseShare.PaidVia.SCREENSHOT, actor=payer_m)
    client.force_login(payer_u)
    pilot_page = client.get(reverse("chat:pilot_thread"), secure=True)
    assert pilot_page.status_code == 200
    assert 'data-pilot-filter="needs_you"' in pilot_page.text
    assert "All settled" in pilot_page.text
    assert 'data-confetti-key="pilot-settled-' in pilot_page.text
