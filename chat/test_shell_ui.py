from datetime import datetime, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from accounts.models import User
from chat.models import Conversation, Message
from chat.selectors import annotate_thread_messages
from chat.services import (
    create_group,
    get_or_create_direct_conversation,
    join_group,
    mark_conversation_read,
    post_conversation_message,
)
from expenses import clock
from expenses.services import create_expense

IST = ZoneInfo("Asia/Kolkata")

pytestmark = pytest.mark.django_db


def _img_file(name="qr.png"):
    buf = BytesIO()
    Image.new("RGB", (16, 16), color=(0, 128, 128)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


def test_annotate_thread_messages_grouping_day_pills_and_receipts(monkeypatch):
    monkeypatch.setattr(clock.timezone, "now", lambda: datetime(2026, 12, 11, 14, 0, tzinfo=IST))
    u1 = User.objects.create_user(username="ui_aman", first_name="Aman")
    u2 = User.objects.create_user(username="ui_kabir", first_name="Kabir")
    dm = get_or_create_direct_conversation(user_a=u1, user_b=u2)

    m1 = post_conversation_message(conversation=dm, sender=u1, text="Yesterday ping")
    m2 = post_conversation_message(conversation=dm, sender=u1, text="First today")
    m3 = post_conversation_message(conversation=dm, sender=u1, text="Second today within 2m")
    m4 = post_conversation_message(conversation=dm, sender=u2, text="Reply")

    Message.objects.filter(pk=m1.pk).update(created_at=datetime(2026, 12, 10, 21, 0, tzinfo=IST))
    Message.objects.filter(pk=m2.pk).update(created_at=datetime(2026, 12, 11, 10, 0, tzinfo=IST))
    Message.objects.filter(pk=m3.pk).update(created_at=datetime(2026, 12, 11, 10, 1, tzinfo=IST))
    Message.objects.filter(pk=m4.pk).update(created_at=datetime(2026, 12, 11, 10, 2, tzinfo=IST))

    rows = list(Message.objects.filter(conversation=dm).select_related("sender").order_by("pk"))
    annotate_thread_messages(rows, viewer_id=u1.pk, peer_last_read_id=m2.pk, is_direct=True)

    assert [r.day_label for r in rows] == ["Yesterday", "Today", "", ""]
    assert rows[1].grouped_with_prev is False and rows[1].grouped_with_next is True
    assert rows[2].grouped_with_prev is True and rows[2].grouped_with_next is False
    assert rows[1].show_receipt is True and rows[1].is_seen_by_peer is True
    assert rows[2].show_receipt is True and rows[2].is_seen_by_peer is False
    assert rows[3].show_receipt is False


def test_shell_renders_theme_scripts_sidebar_and_direct_behalf_attribution(client, monkeypatch):
    monkeypatch.setattr(clock.timezone, "now", lambda: datetime(2026, 12, 11, 12, 0, tzinfo=IST))
    aman = User.objects.create_user(username="sh_aman", first_name="Aman")
    kabir = User.objects.create_user(username="sh_kabir", first_name="Kabir")
    group = create_group(user=aman, name="Goa Trip", display_name="Aman", payment_mode="demo")
    kabir_m = join_group(user=kabir, token=group.invite_token, display_name="Kabir")

    create_expense(
        group=group,
        payer=group.memberships.get(user=aman),
        title="Scooter rent",
        total_paise=40_000,
        due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
        participant_ids=[kabir_m.pk],
        split_mode="equal",
        qr_file=_img_file(),
    )

    dm = get_or_create_direct_conversation(user_a=aman, user_b=kabir)

    client.force_login(kabir)
    chat_list_resp = client.get(reverse("chat:chat_list"), secure=True)
    assert chat_list_resp.status_code == 200
    assert "js/theme.js" in chat_list_resp.text
    assert "js/shell.js" in chat_list_resp.text
    assert 'data-sidebar-filter="due"' in chat_list_resp.text
    assert "💳 Payment request" in chat_list_resp.text

    dm_resp = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    assert dm_resp.status_code == 200
    assert "js/chat.js" in dm_resp.text
    assert "on Aman&#x27;s behalf" in dm_resp.text or "on Aman's behalf" in dm_resp.text

    # Payer viewing Sent tick before peer opens DM.
    client.force_login(aman)
    post_conversation_message(conversation=dm, sender=aman, text="Ping")
    aman_dm = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    assert 'aria-label="Sent"' in aman_dm.text

    # After Kabir reads DM, Aman sees Seen tick.
    latest_id = Message.objects.filter(conversation=dm).order_by("-pk").first().pk
    mark_conversation_read(conversation=dm, user=kabir, up_to_id=latest_id)
    aman_dm_after = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    assert 'aria-label="Seen"' in aman_dm_after.text
