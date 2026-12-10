from datetime import date

import pytest
from django.db import IntegrityError, transaction
from django.urls import reverse

from accounts.models import User
from .models import Conversation, Group, Message
from .services import (
    InvalidMessage,
    create_group,
    get_or_create_pilot_conversation,
    join_group,
    post_message,
    post_pilot_card,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def member(client):
    user = User.objects.create_user(username="chat-user", first_name="Mira")
    client.force_login(user)
    group = create_group(user=user, name="Dinner", display_name="Mira", payment_mode="demo")
    return group.memberships.get()


def test_send_and_poll(client, member):
    url = reverse("chat:messages", args=[member.group_id])
    sent = client.post(url, {"text": "  <script>hello</script>  ", "author": "someone-else"}, secure=True)
    assert sent.status_code == 204 and sent.headers["HX-Trigger"] == "message-sent"
    first = Message.objects.get()
    assert first.sender == member.user and first.text == "<script>hello</script>"
    second = post_message(group=member.group, author=member, text="x" * 500)
    poll = client.get(url, {"after": "not-a-number"}, secure=True)
    assert poll.status_code == 200
    assert "&lt;script&gt;hello&lt;/script&gt;" in poll.text and first.text not in poll.text
    assert [m.pk for m in poll.context["chat_messages"]] == [first.pk, second.pk]
    assert f"?after={second.pk}" in poll.text
    assert [m.pk for m in client.get(url, {"after": first.pk}, secure=True).context["chat_messages"]] == [second.pk]
    for _ in range(2):
        response = client.get(url, {"after": second.pk}, secure=True)
        assert response.status_code == 204 and not response.content


@pytest.mark.parametrize("text", ["", " \n\t ", "x" * 501, "a\x00b"])
def test_invalid_send(client, member, text):
    response = client.post(reverse("chat:messages", args=[member.group_id]), {"text": text}, secure=True)
    assert response.status_code == 400
    assert not Message.objects.exists()


def test_group_isolation(client, member):
    outsider = User.objects.create_user(username="elsewhere")
    other = create_group(user=outsider, name="Other", display_name="Other", payment_mode="demo")
    post_message(group=other, author=other.memberships.get(), text="Private")
    with pytest.raises(InvalidMessage):
        post_message(group=other, author=member, text="Wrong group")
    own_url = reverse("chat:messages", args=[member.group_id])
    assert client.get(own_url, secure=True).status_code == 204
    assert "Private" not in client.get(reverse("chat:group_detail", args=[member.group_id]), secure=True).text
    other_url = reverse("chat:messages", args=[other.pk])
    assert client.get(reverse("chat:group_detail", args=[other.pk]), secure=True).status_code == 404
    assert client.get(other_url, secure=True).status_code == 404
    assert client.post(other_url, {"text": "Wrong group"}, secure=True).status_code == 404
    assert Message.objects.count() == 1


def test_initial_history_is_latest_fifty_in_order(client, member):
    conv = Conversation.objects.get(group=member.group)
    rows = Message.objects.bulk_create([
        Message(conversation=conv, sender=member.user, group=member.group, text=f"Message {i}")
        for i in range(55)
    ])
    page = client.get(reverse("chat:group_detail", args=[member.group_id]), secure=True)
    assert [m.pk for m in page.context["chat_messages"]] == [m.pk for m in rows[-50:]]
    assert f"?after={rows[-1].pk}" in page.text


def test_db_rejects_blank_message(member):
    conv = Conversation.objects.get(group=member.group)
    with pytest.raises(IntegrityError), transaction.atomic():
        Message.objects.create(conversation=conv, sender=member.user, group=member.group, text=" \t")


def test_chat_marks_own_other_and_pilot_messages(client, member):
    other_user = User.objects.create_user(username="second")
    other = join_group(user=other_user, token=member.group.invite_token, display_name="Aman")
    post_message(group=member.group, author=member, text="Hello")
    post_message(group=member.group, author=other, text="Hi there")
    pilot_conv = get_or_create_pilot_conversation(user=member.user)
    post_pilot_card(conversation=pilot_conv, kind=Message.Kind.PILOT, text="Private note")

    page = client.get(reverse("chat:group_detail", args=[member.group_id]), secure=True)
    assert page.text.count('class="chat chat-end"') == 1
    assert page.text.count('class="chat chat-start"') == 1
    assert "Private note" not in page.text

    inbox = client.get(reverse("chat:pilot_thread"), secure=True)
    assert 'class="chat chat-start"' in inbox.text
    assert 'badge-sm">Pilot</span>' in inbox.text
    assert "Private note" in inbox.text

    group_conv = Conversation.objects.get(group=member.group)
    with pytest.raises(IntegrityError), transaction.atomic():
        Message.objects.create(
            conversation=group_conv,
            group=member.group,
            sender=None,
            text="Unaddressed",
        )

    with pytest.raises(IntegrityError), transaction.atomic():
        Group.objects.create(
            name="Bad Real",
            created_by=other_user,
            payment_mode="real",
            simulated_today=date(2026, 12, 12),
        )
