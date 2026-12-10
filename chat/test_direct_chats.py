from datetime import datetime
from zoneinfo import ZoneInfo

from django.urls import reverse
import pytest

from accounts.models import User
from chat.models import Conversation, Message
from chat.selectors import unread_count
from chat.services import (
    create_group,
    get_or_create_direct_conversation,
    get_or_create_pilot_conversation,
    join_group,
    post_conversation_message,
)
from expenses import clock
from expenses.services import create_expense
from payments.providers import RazorpayProvider
from payments.services import create_share_payment_link

IST = ZoneInfo("Asia/Kolkata")

pytestmark = pytest.mark.django_db


def test_join_group_is_lazy_and_people_list_creates_dm_on_action(client):
    aman_u = User.objects.create_user(username="dm_aman", first_name="Aman")
    kabir_u = User.objects.create_user(username="dm_kabir", first_name="Kabir")
    riya_u = User.objects.create_user(username="dm_riya", first_name="Riya")
    stranger_u = User.objects.create_user(username="dm_stranger", first_name="Stranger")

    goa = create_group(user=aman_u, name="Goa", display_name="Aman", payment_mode="demo")
    flat = create_group(user=aman_u, name="Flat", display_name="Aman", payment_mode="real")
    join_group(user=kabir_u, token=goa.invite_token, display_name="Kabir")
    join_group(user=kabir_u, token=flat.invite_token, display_name="Kabir")
    join_group(user=riya_u, token=flat.invite_token, display_name="Riya")

    # Joining groups creates zero direct conversations eagerly.
    assert Conversation.objects.filter(kind=Conversation.Kind.DIRECT).count() == 0

    # People list for Aman shows both Kabir (2 shared groups) and Riya (1 shared group), not Stranger.
    client.force_login(aman_u)
    new_page = client.get(reverse("chat:new_chat"), secure=True)
    assert new_page.status_code == 200
    assert "Kabir" in new_page.text
    assert "Flat, Goa" in new_page.text
    assert "Riya" in new_page.text
    assert "Stranger" not in new_page.text
    assert Conversation.objects.filter(kind=Conversation.Kind.DIRECT).count() == 0

    # Group Members modal also offers a "Message" button for other members.
    group_page = client.get(reverse("chat:group_detail", args=[goa.pk]), secure=True)
    assert 'name="user_id"' in group_page.text

    # Trying to DM a stranger via /chats/new/ returns 404; self DM returns 400.
    assert client.post(reverse("chat:new_chat"), {"user_id": str(stranger_u.pk)}, secure=True).status_code == 404
    assert client.post(reverse("chat:new_chat"), {"user_id": str(aman_u.pk)}, secure=True).status_code == 400

    # Clicking Message on Kabir creates the direct conversation and redirects there.
    open_dm = client.post(reverse("chat:new_chat"), {"user_id": str(kabir_u.pk)}, secure=True)
    dm = Conversation.objects.get(kind=Conversation.Kind.DIRECT)
    assert open_dm.status_code == 302
    assert open_dm.url == reverse("chat:chat_detail", args=[dm.pk])


def test_direct_chat_messaging_summary_and_permissions(client):
    aman_u = User.objects.create_user(username="c_aman", first_name="Aman")
    kabir_u = User.objects.create_user(username="c_kabir", first_name="Kabir")
    outsider_u = User.objects.create_user(username="c_outsider", first_name="Outsider")

    dm = get_or_create_direct_conversation(user_a=aman_u, user_b=kabir_u)
    client.force_login(aman_u)

    send_resp = client.post(
        reverse("chat:chat_send", args=[dm.pk]),
        {"text": "Hey Kabir, splitting the cab?"},
        secure=True,
    )
    assert send_resp.status_code == 204
    assert send_resp["HX-Trigger"] == "message-sent"
    assert unread_count(dm, aman_u) == 0
    assert unread_count(dm, kabir_u) == 1

    # Kabir sees unread count on /chats/ and /chats/summary/, then marks read by opening chat.
    client.force_login(kabir_u)
    summary_before = client.get(reverse("chat:chat_summary"), secure=True).json()
    assert summary_before["chat_unread"] == 1
    list_page = client.get(reverse("chat:chat_list"), secure=True)
    assert "Aman" in list_page.text
    assert "Hey Kabir, splitting the cab?" in list_page.text

    dm_page = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    assert dm_page.status_code == 200
    assert "Hey Kabir, splitting the cab?" in dm_page.text
    assert unread_count(dm, kabir_u) == 0

    # Pilot thread rejects human chat_send with 400.
    pilot_conv = get_or_create_pilot_conversation(user=kabir_u)
    assert (
        client.post(reverse("chat:chat_send", args=[pilot_conv.pk]), {"text": "hi"}, secure=True).status_code
        == 400
    )

    # Opening pilot conversation URL redirects cleanly to /pilot/.
    pilot_url_redir = client.get(reverse("chat:chat_detail", args=[pilot_conv.pk]), secure=True)
    assert pilot_url_redir.status_code == 302
    assert pilot_url_redir.url == reverse("chat:pilot_thread")

    # Outsider gets 404 on chat_detail, chat_messages, and chat_send.
    client.force_login(outsider_u)
    assert client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True).status_code == 404
    assert client.get(reverse("chat:chat_messages", args=[dm.pk]), secure=True).status_code == 404
    assert client.post(reverse("chat:chat_send", args=[dm.pk]), {"text": "sniff"}, secure=True).status_code == 404


def test_viewer_relative_cards_with_check_payment_and_cross_group_pilot_totals(client, monkeypatch):
    monkeypatch.setattr(clock.timezone, "now", lambda: datetime(2026, 12, 10, 12, 0, tzinfo=IST))
    aman_u = User.objects.create_user(username="p_aman", first_name="Aman")
    kabir_u = User.objects.create_user(username="p_kabir", first_name="Kabir")

    g_demo = create_group(user=aman_u, name="Demo Trip", display_name="Aman", payment_mode="demo")
    g_real = create_group(user=kabir_u, name="Real Flat", display_name="Kabir", payment_mode="real")
    aman_d = g_demo.memberships.get(user=aman_u)
    kabir_d = join_group(user=kabir_u, token=g_demo.invite_token, display_name="Kabir")
    kabir_r = g_real.memberships.get(user=kabir_u)
    aman_r = join_group(user=aman_u, token=g_real.invite_token, display_name="Aman")

    # Aman is owed ₹250 from Kabir in g_demo; Aman owes ₹400 to Kabir in g_real.
    exp_demo = create_expense(
        group=g_demo,
        payer=aman_d,
        title="Scooter",
        total_paise=25_000,
        due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
        participant_ids=[kabir_d.pk],
        split_mode="equal",
        include_payer=False,
    )
    create_expense(
        group=g_real,
        payer=kabir_r,
        title="Wifi",
        total_paise=40_000,
        due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
        participant_ids=[aman_r.pk],
        split_mode="equal",
        include_payer=False,
    )

    demo_share = exp_demo.shares.get(member=kabir_d)
    fake_provider = RazorpayProvider(
        key_id="rzp_test_key",
        key_secret="secret",
        client=type(
            "FakeClient",
            (),
            {
                "payment_link": type(
                    "PL",
                    (),
                    {
                        "create": staticmethod(lambda _p, **_kw: {"id": "plink_vr_1", "short_url": "https://rzp.io/i/vr1"}),
                        "fetch": staticmethod(lambda _i, **_kw: {"status": "created"}),
                        "cancel": staticmethod(lambda _i, **_kw: {"status": "cancelled"}),
                    },
                )()
            },
        )(),
    )
    create_share_payment_link(share=demo_share, provider=fake_provider, callback_base_url="https://splitpilot.test")

    dm = get_or_create_direct_conversation(user_a=aman_u, user_b=kabir_u)
    client.force_login(aman_u)
    aman_dm = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    # In the single DM between Aman & Kabir: Aman sees BOTH "Requested from Kabir" (Scooter) and "Pay to Kabir" (Wifi),
    # with Check payment on Scooter (demo link) and NO Pay button on Scooter or Wifi (real).
    assert "Requested from" in aman_dm.text
    assert "Pay to" in aman_dm.text
    assert reverse("share_check_payment", args=[g_demo.pk, demo_share.pk]) in aman_dm.text
    assert reverse("share_pay_razorpay", args=[g_demo.pk, demo_share.pk]) not in aman_dm.text

    # /pilot/ shows both Owed to you (₹250) and You owe (₹400) across groups!
    pilot_page = client.get(reverse("chat:pilot_thread"), secure=True)
    assert pilot_page.status_code == 200
    assert "₹250" in pilot_page.text
    assert "₹400" in pilot_page.text
    assert "Scooter" in pilot_page.text

    # Also test unread follow-up poll in /pilot/messages/ and chat_send rejection on Pilot.
    pilot_conv = get_or_create_pilot_conversation(user=aman_u)
    last_id = pilot_conv.messages.order_by("-pk").values_list("pk", flat=True).first()
    assert client.get(reverse("chat:pilot_messages"), {"after": last_id}, secure=True).status_code == 204
    assert client.post(reverse("chat:chat_send", args=[pilot_conv.pk]), {"text": "hi"}, secure=True).status_code == 400
