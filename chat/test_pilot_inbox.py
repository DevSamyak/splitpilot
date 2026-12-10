from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.urls import reverse
from PIL import Image
import pytest

from accounts.models import User
from chat.models import Conversation, Message
from chat.selectors import (
    conversations_for_user,
    group_messages,
    group_messages_after,
    messages as conversation_messages,
    unread_count,
)
from chat.services import (
    InvalidMessage,
    create_group,
    get_or_create_direct_conversation,
    get_or_create_pilot_conversation,
    join_group,
    post_message,
    post_pilot_card,
)
from expenses import clock
from expenses.models import ExpenseShare
from expenses.services import create_expense, mark_share_paid

IST = ZoneInfo("Asia/Kolkata")

pytestmark = pytest.mark.django_db


def _img_file(name: str = "qr.png") -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (32, 32), color=(15, 118, 110)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


@pytest.fixture(autouse=True)
def isolated_media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def group_members(monkeypatch):
    monkeypatch.setattr(clock.timezone, "now", lambda: datetime(2026, 12, 10, 12, 0, tzinfo=IST))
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
    }


def test_direct_chat_payment_isolation_and_pilot_thread(client, group_members):
    g = group_members
    group = g["group"]

    human = post_message(group=group, author=g["aman"], text="Dinner split coming up")

    create_expense(
        group=group,
        payer=g["aman"],
        title="Beach Shack",
        total_paise=30_000,
        due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
        participant_ids=[g["kabir"].pk, g["riya"].pk],
        split_mode="equal",
        qr_file=_img_file(),
    )

    # Group stream stays clean; Pilot tab is absent from group header.
    assert [m.pk for m in group_messages(group)] == [human.pk]
    assert list(group_messages_after(group, human.pk)) == []

    dm_ak = get_or_create_direct_conversation(user_a=g["aman_u"], user_b=g["kabir_u"])
    dm_ar = get_or_create_direct_conversation(user_a=g["aman_u"], user_b=g["riya_u"])
    aman_pilot = get_or_create_pilot_conversation(user=g["aman_u"])

    assert unread_count(dm_ak, g["kabir_u"]) == 1
    assert unread_count(dm_ar, g["riya_u"]) == 1

    client.force_login(g["kabir_u"])
    chat_page = client.get(reverse("chat:group_detail", args=[group.pk]), secure=True)
    assert "Beach Shack" not in chat_page.text
    assert 'id="pilot-unread-badge"' not in chat_page.text
    assert unread_count(dm_ak, g["kabir_u"]) == 1

    # Kabir opens direct chat with Aman -> sees payment_request card with QR & Razorpay button, marks DM read.
    kabir_dm = client.get(reverse("chat:chat_detail", args=[dm_ak.pk]), secure=True)
    assert kabir_dm.status_code == 200
    assert "Beach Shack" in kabir_dm.text
    assert "₹100" in kabir_dm.text
    assert "12 Dec 2026, 18:00 IST" in kabir_dm.text
    req_msg = conversation_messages(dm_ak)[0]
    assert reverse("chat:chat_attachment", args=[dm_ak.pk, req_msg.pk]) in kabir_dm.text
    assert "Pay with Razorpay (demo)" in kabir_dm.text
    assert "I've paid — upload screenshot" in kabir_dm.text
    assert 'title="Screenshot proof upload opens in Phase 6"' in kabir_dm.text
    assert "You requested" not in kabir_dm.text
    assert unread_count(dm_ak, g["kabir_u"]) == 0

    # Polling new messages in Kabir's DM delivers follow-ups and advances cursor; Riya/Meera/outsider get 404.
    follow_up = post_pilot_card(
        conversation=dm_ak, kind=Message.Kind.PILOT, text="Heads up Kabir!"
    )
    assert unread_count(dm_ak, g["kabir_u"]) == 1
    poll_new = client.get(
        reverse("chat:chat_messages", args=[dm_ak.pk]), {"after": req_msg.pk}, secure=True
    )
    assert poll_new.status_code == 200
    assert "Heads up Kabir!" in poll_new.text
    assert unread_count(dm_ak, g["kabir_u"]) == 0
    assert (
        client.get(
            reverse("chat:chat_messages", args=[dm_ak.pk]), {"after": follow_up.pk}, secure=True
        ).status_code
        == 204
    )

    # Viewer-relative card check: Aman sees "Requested from Kabir" and NO Pay button in the same DM.
    client.force_login(g["aman_u"])
    aman_dm = client.get(reverse("chat:chat_detail", args=[dm_ak.pk]), secure=True)
    assert aman_dm.status_code == 200
    assert "Requested from" in aman_dm.text and "Kabir" in aman_dm.text
    assert "Pay with Razorpay (demo)" not in aman_dm.text
    assert "I've paid — upload screenshot" not in aman_dm.text

    # Payer opens /pilot/: sees owed_to_you totals, open request progress, and "You requested" line.
    pilot_page = client.get(reverse("chat:pilot_thread"), secure=True)
    assert pilot_page.status_code == 200
    assert "You requested ₹200 from Kabir and Riya for Beach Shack (Goa Trip)." in pilot_page.text
    assert "Owed to you" in pilot_page.text
    assert reverse("expenses:dashboard", args=[group.pk]) in pilot_page.text
    assert "Heads up Kabir!" not in pilot_page.text
    assert unread_count(aman_pilot, g["aman_u"]) == 0

    # /groups/<id>/pilot/ redirects group members to /pilot/, returns 404 for outsiders.
    redir = client.get(reverse("chat:pilot_inbox", args=[group.pk]), secure=True)
    assert redir.status_code == 302
    assert redir.url == reverse("chat:pilot_thread")

    # Riya and Meera and Outsider cannot view Aman<->Kabir's DM or its attachment.
    for denied in (g["riya_u"], g["meera_u"], g["outsider_u"]):
        client.force_login(denied)
        assert client.get(reverse("chat:chat_detail", args=[dm_ak.pk]), secure=True).status_code == 404
        assert client.get(reverse("chat:chat_messages", args=[dm_ak.pk]), secure=True).status_code == 404
        assert (
            client.get(reverse("chat:chat_attachment", args=[dm_ak.pk, req_msg.pk]), secure=True).status_code
            == 404
        )
    assert client.get(reverse("chat:pilot_inbox", args=[group.pk]), secure=True).status_code == 404

    # Meera (uninvolved) has no DMs and an empty Pilot thread.
    client.force_login(g["meera_u"])
    assert not [s for s in conversations_for_user(g["meera_u"]) if s.conversation.kind == Conversation.Kind.DIRECT]
    meera_pilot = client.get(reverse("chat:pilot_thread"), secure=True)
    assert meera_pilot.status_code == 200
    assert "No Pilot events yet." in meera_pilot.text


def test_attachment_isolation_settled_badge_and_real_group_hides_razorpay(client, group_members):
    g = group_members
    group = g["group"]
    share_k = ExpenseShare.objects.create(
        expense=create_expense(
            group=group,
            payer=g["aman"],
            title="Cab",
            total_paise=10_000,
            due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
            participant_ids=[g["riya"].pk],
            split_mode="equal",
        ),
        member=g["kabir"],
        amount_paise=5_000,
    )
    dm_ak = get_or_create_direct_conversation(user_a=g["aman_u"], user_b=g["kabir_u"])
    msg = post_pilot_card(
        conversation=dm_ak,
        kind=Message.Kind.PILOT,
        text="Attached proof reference",
        payload={"expense_id": share_k.expense_id, "share_id": share_k.pk},
        attachment=_img_file("att.png"),
    )
    att_url = reverse("chat:chat_attachment", args=[dm_ak.pk, msg.pk])

    for other_u in (g["riya_u"], g["outsider_u"]):
        client.force_login(other_u)
        assert client.get(att_url, secure=True).status_code == 404

    for allowed_u in (g["kabir_u"], g["aman_u"]):
        client.force_login(allowed_u)
        ok = client.get(att_url, secure=True)
        assert ok.status_code == 200
        assert ok["Cache-Control"] == "private, no-store"
        assert ok["X-Content-Type-Options"] == "nosniff"

    # When both shares settle via Razorpay, Aman's Pilot thread has unread settled:<expense_id> badge.
    riya_share = share_k.expense.shares.get(member=g["riya"])
    mark_share_paid(share=share_k, via=ExpenseShare.PaidVia.RAZORPAY, actor=None)
    mark_share_paid(share=riya_share, via=ExpenseShare.PaidVia.RAZORPAY, actor=None)
    aman_pilot = get_or_create_pilot_conversation(user=g["aman_u"])
    assert Message.objects.filter(conversation=aman_pilot, dedupe_key=f"settled:{share_k.expense_id}").count() == 1
    assert unread_count(aman_pilot, g["aman_u"]) >= 1

    # Real group hides Razorpay button and shows fallback when QR missing.
    real_group = create_group(user=g["aman_u"], name="Real Split", display_name="Aman", payment_mode="real")
    aman_r = real_group.memberships.get(user=g["aman_u"])
    kabir_r = join_group(user=g["kabir_u"], token=real_group.invite_token, display_name="Kabir")
    hist_exp = create_expense(
        group=real_group,
        payer=aman_r,
        title="Historical Bill",
        total_paise=20_000,
        due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
        participant_ids=[kabir_r.pk],
        split_mode="equal",
        qr_file=None,
    )
    assert not hist_exp.qr_image

    client.force_login(g["kabir_u"])
    dm_page = client.get(reverse("chat:chat_detail", args=[dm_ak.pk]), secure=True)
    assert dm_page.status_code == 200
    assert "Historical Bill" in dm_page.text
    assert "QR image not attached" in dm_page.text
    assert "Historical Bill" in dm_page.text

    # Pilot cards cannot be posted to a group conversation (service and DB).
    real_conv = Conversation.objects.get(group=real_group)
    with pytest.raises(InvalidMessage):
        post_pilot_card(conversation=real_conv, kind=Message.Kind.PILOT, text="Blocked")
    with pytest.raises(IntegrityError), transaction.atomic():
        Message.objects.create(
            conversation=real_conv,
            group=real_group,
            sender=None,
            kind=Message.Kind.PILOT,
            text="Bad constraint",
        )
