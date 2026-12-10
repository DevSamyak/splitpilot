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
from chat.selectors import group_messages, group_messages_after, pilot_inbox, pilot_inbox_after, pilot_unread_count
from chat.services import InvalidMessage, create_group, join_group, post_message, post_pilot_message
from expenses import clock
from expenses.models import Expense
from expenses.services import create_expense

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


def test_pilot_inbox_isolation_matrix_and_unread_badge(client, group_members):
    g = group_members
    group = g["group"]

    # Human group chat message visible to all group members.
    human = post_message(group=group, author=g["aman"], text="Dinner split coming up")

    # Expense from Aman for Kabir and Riya (Meera uninvolved).
    expense = create_expense(
        group=group,
        payer=g["aman"],
        title="Beach Shack",
        total_paise=30_000,
        due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
        participant_ids=[g["kabir"].pk, g["riya"].pk],
        split_mode="equal",
        qr_file=_img_file(),
    )

    # Group stream stays clean for every member; idle poll returns empty 204.
    assert [m.pk for m in group_messages(group)] == [human.pk]
    assert list(group_messages_after(group, human.pk)) == []

    client.force_login(g["kabir_u"])
    chat_page = client.get(reverse("chat:group_detail", args=[group.pk]), secure=True)
    assert "Beach Shack" not in chat_page.text
    assert 'id="pilot-unread-badge"' in chat_page.text
    assert pilot_unread_count(g["kabir"]) == 1
    idle_group_poll = client.get(
        reverse("chat:messages", args=[group.pk]), {"after": human.pk}, secure=True
    )
    assert idle_group_poll.status_code == 204 and not idle_group_poll.content

    # Opening group_detail did NOT clear Kabir's unread badge.
    g["kabir"].refresh_from_db()
    assert g["kabir"].pilot_last_seen_id == 0

    # Kabir opens Pilot inbox: sees only their payment request, advances pilot_last_seen_id.
    kabir_inbox = client.get(reverse("chat:pilot_inbox", args=[group.pk]), secure=True)
    assert kabir_inbox.status_code == 200
    assert "Beach Shack" in kabir_inbox.text
    assert "₹100" in kabir_inbox.text
    assert "12 Dec 2026, 18:00 IST" in kabir_inbox.text
    assert reverse("expenses:expense_qr", args=[group.pk, expense.pk]) in kabir_inbox.text
    assert "I've paid — upload screenshot" in kabir_inbox.text
    assert 'title="Screenshot proof upload opens in Phase 6"' in kabir_inbox.text
    assert "Sent Pilot payment requests" not in kabir_inbox.text
    pilot_section = kabir_inbox.text.split('<section id="pilot-history"', 1)[1].split("</section>", 1)[0]
    assert "Riya" not in pilot_section

    g["kabir"].refresh_from_db()
    assert g["kabir"].pilot_last_seen_id > 0
    assert pilot_unread_count(g["kabir"]) == 0

    # Kabir probes pilot_messages with after=0 and after=<payer/riya message boundaries> -> never sees Riya's or Aman's messages.
    kabir_msg = pilot_inbox(g["kabir"])[0]
    riya_msg = pilot_inbox(g["riya"])[0]
    aman_msg = pilot_inbox(g["aman"])[0]

    for cursor in [0, riya_msg.pk - 1, riya_msg.pk, aman_msg.pk - 1, aman_msg.pk, kabir_msg.pk]:
        poll = client.get(
            reverse("chat:pilot_messages", args=[group.pk]), {"after": cursor}, secure=True
        )
        if cursor >= kabir_msg.pk:
            assert poll.status_code == 204
        else:
            assert poll.status_code == 200
            assert "Riya" not in poll.text
            assert "Sent Pilot payment requests" not in poll.text
            assert [m.pk for m in poll.context["pilot_messages"]] == [kabir_msg.pk]

    # Live poll delivers a new Pilot message to Kabir and advances last seen.
    follow_up = post_pilot_message(
        group=group, recipient=g["kabir"], kind=Message.Kind.PILOT, text="Heads up Kabir!"
    )
    assert pilot_unread_count(g["kabir"]) == 1
    poll_new = client.get(
        reverse("chat:pilot_messages", args=[group.pk]), {"after": kabir_msg.pk}, secure=True
    )
    assert poll_new.status_code == 200
    assert "Heads up Kabir!" in poll_new.text
    g["kabir"].refresh_from_db()
    assert g["kabir"].pilot_last_seen_id == follow_up.pk
    assert pilot_unread_count(g["kabir"]) == 0

    # Payer (Aman) sees confirmation card with debtor list + dashboard link, NEVER Kabir's follow-up or debtor cards.
    client.force_login(g["aman_u"])
    aman_inbox = client.get(reverse("chat:pilot_inbox", args=[group.pk]), secure=True)
    assert "Beach Shack" in aman_inbox.text
    assert "Kabir" in aman_inbox.text and "Riya" in aman_inbox.text
    assert reverse("expenses:dashboard", args=[group.pk]) in aman_inbox.text
    assert "Heads up Kabir!" not in aman_inbox.text
    assert "I've paid — upload screenshot" not in aman_inbox.text

    # Third member (Meera) sees an empty Pilot inbox.
    client.force_login(g["meera_u"])
    meera_inbox = client.get(reverse("chat:pilot_inbox", args=[group.pk]), secure=True)
    assert meera_inbox.status_code == 200
    assert "Your private Pilot inbox is empty" in meera_inbox.text
    assert "Beach Shack" not in meera_inbox.text

    # Non-member outsider gets 404 on Pilot inbox, poll, and attachment URLs.
    client.force_login(g["outsider_u"])
    assert client.get(reverse("chat:pilot_inbox", args=[group.pk]), secure=True).status_code == 404
    assert client.get(reverse("chat:pilot_messages", args=[group.pk]), secure=True).status_code == 404


def test_pilot_attachment_isolation_and_real_group_hides_razorpay_placeholder(client, group_members):
    g = group_members
    group = g["group"]

    msg = post_pilot_message(
        group=group,
        recipient=g["kabir"],
        kind=Message.Kind.PILOT,
        text="Attached proof reference",
        attachment=_img_file("att.png"),
    )
    att_url = reverse("chat:pilot_attachment", args=[group.pk, msg.pk])

    # Only recipient Kabir can download the attachment; Aman (even group creator), Riya, and outsider get 404.
    for other_u in (g["aman_u"], g["riya_u"], g["outsider_u"]):
        client.force_login(other_u)
        assert client.get(att_url, secure=True).status_code == 404

    client.force_login(g["kabir_u"])
    ok = client.get(att_url, secure=True)
    assert ok.status_code == 200
    assert ok["Cache-Control"] == "private, no-store"
    assert ok["X-Content-Type-Options"] == "nosniff"

    # Historical expense with missing QR still renders a readable payment_request card in real group, without Razorpay placeholder.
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

    inbox = client.get(reverse("chat:pilot_inbox", args=[real_group.pk]), secure=True)
    assert inbox.status_code == 200
    assert "Historical Bill" in inbox.text
    assert "Historical request" in inbox.text
    assert "Pay with Razorpay" not in inbox.text

    # Service rejects cross-group recipient and invalid text.
    with pytest.raises(InvalidMessage):
        post_pilot_message(group=real_group, recipient=g["kabir"], kind=Message.Kind.PILOT, text="Cross group")
    with pytest.raises(InvalidMessage):
        post_pilot_message(group=real_group, recipient=kabir_r, kind=Message.Kind.PILOT, text="   ")
    real_conv = Conversation.objects.get(group=real_group)
    with pytest.raises(IntegrityError), transaction.atomic():
        Message.objects.create(
            conversation=real_conv,
            group=real_group,
            sender=None,
            author=None,
            recipient=None,
            kind=Message.Kind.PILOT,
            text="Bad constraint",
        )
