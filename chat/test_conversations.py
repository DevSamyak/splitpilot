from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connections, transaction
from PIL import Image
import pytest

from accounts.models import User
from .models import Conversation, ConversationMember, Message
from .selectors import (
    conversation_for_user_or_404,
    conversations_for_user,
    group_conversation_or_404,
    group_messages,
    messages as conversation_messages,
    messages_after as conversation_messages_after,
    unread_count,
)
from .services import (
    InvalidConversation,
    InvalidMessage,
    create_group,
    create_group_conversation,
    get_or_create_direct_conversation,
    get_or_create_pilot_conversation,
    join_group,
    mark_conversation_read,
    post_conversation_message,
    post_pilot_card,
)

pytestmark = pytest.mark.django_db


def _png_file(name: str = "proof.png") -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (24, 24), color=(15, 118, 110)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


@pytest.fixture
def users():
    return {
        "aman": User.objects.create_user(username="conv_aman", first_name="Aman"),
        "kabir": User.objects.create_user(username="conv_kabir", first_name="Kabir"),
        "riya": User.objects.create_user(username="conv_riya", first_name="Riya"),
    }


def test_group_creation_and_join_sync_group_conversation(users):
    group = create_group(user=users["aman"], name="Coorg", display_name="Aman", payment_mode="demo")
    conv = Conversation.objects.get(kind=Conversation.Kind.GROUP, group=group)
    assert list(conv.members.values_list("user_id", flat=True)) == [users["aman"].pk]

    join_group(user=users["kabir"], token=group.invite_token, display_name="Kabir")
    join_group(user=users["kabir"], token=group.invite_token, display_name="Kabir Again")
    # Standalone create_group_conversation call is idempotent.
    conv_again = create_group_conversation(group=group)
    assert conv_again.pk == conv.pk
    assert set(conv.members.values_list("user_id", flat=True)) == {users["aman"].pk, users["kabir"].pk}

    member, resolved = group_conversation_or_404(users["kabir"], group.pk)
    assert member.user == users["kabir"]
    assert resolved.pk == conv.pk


def test_direct_and_pilot_conversation_creation_symmetry_and_validation(users):
    with pytest.raises(InvalidConversation):
        get_or_create_direct_conversation(user_a=users["aman"], user_b=users["aman"])

    d1 = get_or_create_direct_conversation(user_a=users["aman"], user_b=users["kabir"])
    d2 = get_or_create_direct_conversation(user_a=users["kabir"], user_b=users["aman"])
    assert d1.pk == d2.pk
    assert d1.kind == Conversation.Kind.DIRECT
    assert set(d1.members.values_list("user_id", flat=True)) == {users["aman"].pk, users["kabir"].pk}

    p1 = get_or_create_pilot_conversation(user=users["aman"])
    p2 = get_or_create_pilot_conversation(user=users["aman"])
    assert p1.pk == p2.pk
    assert p1.kind == Conversation.Kind.PILOT
    assert list(p1.members.values_list("user_id", flat=True)) == [users["aman"].pk]


@pytest.mark.django_db(transaction=True)
def test_concurrent_direct_and_pilot_conversation_creation(users):
    barrier_direct = Barrier(2)

    def make_direct(reverse_order: bool) -> int:
        try:
            barrier_direct.wait(timeout=10)
            if reverse_order:
                conv = get_or_create_direct_conversation(user_a=users["kabir"], user_b=users["aman"])
            else:
                conv = get_or_create_direct_conversation(user_a=users["aman"], user_b=users["kabir"])
            return conv.pk
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        direct_ids = list(pool.map(make_direct, [False, True]))

    assert direct_ids[0] == direct_ids[1]
    assert Conversation.objects.filter(kind=Conversation.Kind.DIRECT).count() == 1
    assert ConversationMember.objects.filter(conversation_id=direct_ids[0]).count() == 2

    barrier_pilot = Barrier(2)

    def make_pilot(_idx: int) -> int:
        try:
            barrier_pilot.wait(timeout=10)
            return get_or_create_pilot_conversation(user=users["riya"]).pk
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        pilot_ids = list(pool.map(make_pilot, [0, 1]))

    assert pilot_ids[0] == pilot_ids[1]
    assert Conversation.objects.filter(kind=Conversation.Kind.PILOT, members__user=users["riya"]).count() == 1


def test_group_conversation_rejects_pilot_in_service_and_db(users):
    group = create_group(user=users["aman"], name="Trek", display_name="Aman", payment_mode="real")
    group_conv = Conversation.objects.get(group=group)

    for pilot_kind in (
        Message.Kind.PILOT,
        Message.Kind.EXPENSE_CARD,
        Message.Kind.PAYMENT_REQUEST,
        Message.Kind.REMINDER,
        Message.Kind.PROOF_RESULT,
    ):
        with pytest.raises(InvalidMessage):
            post_pilot_card(conversation=group_conv, kind=pilot_kind, text="Not allowed")

        with pytest.raises(IntegrityError), transaction.atomic():
            Message.objects.create(conversation=group_conv, sender=None, kind=pilot_kind, text="DB blocked")

    with pytest.raises(InvalidMessage):
        post_conversation_message(
            conversation=group_conv,
            sender=users["aman"],
            text="Proof not allowed in group",
            kind=Message.Kind.PROOF,
            attachment=_png_file(),
        )

    with pytest.raises(IntegrityError), transaction.atomic():
        Message.objects.create(
            conversation=group_conv,
            sender=users["aman"],
            kind=Message.Kind.PROOF,
            text="DB blocked proof in group",
        )

    with pytest.raises(IntegrityError), transaction.atomic():
        Message.objects.create(
            conversation=group_conv,
            sender=None,
            kind=Message.Kind.TEXT,
            text="Text needs a sender",
        )

    direct_conv = get_or_create_direct_conversation(user_a=users["aman"], user_b=users["kabir"])
    with pytest.raises(IntegrityError), transaction.atomic():
        Conversation.objects.filter(pk=direct_conv.pk).update(kind=Conversation.Kind.GROUP)
    with pytest.raises(IntegrityError), transaction.atomic():
        Message.objects.create(
            conversation=direct_conv,
            sender=None,
            kind=Message.Kind.TEXT,
            text="Null sender text",
        )
    assert group_messages(group) == []


def test_post_pilot_card_dedupe_key_idempotency_and_constraints(users):
    direct_ak = get_or_create_direct_conversation(user_a=users["aman"], user_b=users["kabir"])
    direct_ar = get_or_create_direct_conversation(user_a=users["aman"], user_b=users["riya"])

    m1 = post_pilot_card(
        conversation=direct_ak,
        kind=Message.Kind.PAYMENT_REQUEST,
        text="Aman requested ₹150 from you.",
        payload={"expense_id": 10, "share_id": 42},
        dedupe_key="req:42",
    )
    m2 = post_pilot_card(
        conversation=direct_ak,
        kind=Message.Kind.PAYMENT_REQUEST,
        text="Aman requested ₹150 from you (retry).",
        payload={"expense_id": 10, "share_id": 42},
        dedupe_key="req:42",
    )
    assert m1.pk == m2.pk
    assert direct_ak.messages.filter(dedupe_key="req:42").count() == 1

    # Different conversations may reuse the same dedupe_key independently; blank keys do not collide.
    other = post_pilot_card(
        conversation=direct_ar,
        kind=Message.Kind.PAYMENT_REQUEST,
        text="Same key in different conversation",
        dedupe_key="req:42",
    )
    assert other.pk != m1.pk

    post_pilot_card(conversation=direct_ak, kind=Message.Kind.PILOT, text="No key 1")
    post_pilot_card(conversation=direct_ak, kind=Message.Kind.PILOT, text="No key 2")

    with pytest.raises(IntegrityError), transaction.atomic():
        Message.objects.create(
            conversation=direct_ak,
            sender=None,
            kind=Message.Kind.PAYMENT_REQUEST,
            text="DB rejects duplicate key",
            dedupe_key="req:42",
        )


def test_unread_counts_mark_read_ordering_and_member_isolation(users):
    pilot_aman = get_or_create_pilot_conversation(user=users["aman"])
    direct_ak = get_or_create_direct_conversation(user_a=users["aman"], user_b=users["kabir"])
    direct_ar = get_or_create_direct_conversation(user_a=users["aman"], user_b=users["riya"])

    # Riya cannot post into or read Aman<->Kabir's direct conversation.
    with pytest.raises(InvalidMessage):
        post_conversation_message(conversation=direct_ak, sender=users["riya"], text="Intruder")
    with pytest.raises(InvalidConversation):
        mark_conversation_read(conversation=direct_ak, user=users["riya"])

    assert conversation_for_user_or_404(users["aman"], direct_ak.pk).pk == direct_ak.pk
    from django.http import Http404

    with pytest.raises(Http404):
        conversation_for_user_or_404(users["riya"], direct_ak.pk)

    # Aman sends a message in direct_ak -> Kabir has 1 unread, Aman has 0 unread for own message.
    msg_a = post_conversation_message(conversation=direct_ak, sender=users["aman"], text="Hey Kabir")
    assert unread_count(direct_ak, users["aman"]) == 0
    assert unread_count(direct_ak, users["kabir"]) == 1

    # Pilot card in direct_ak counts as unread for BOTH Aman and Kabir because sender is NULL.
    card_ak = post_pilot_card(
        conversation=direct_ak,
        kind=Message.Kind.REMINDER,
        text="Reminder: ₹100 due",
        dedupe_key="rem:99:heads_up",
    )
    assert unread_count(direct_ak, users["aman"]) == 1
    assert unread_count(direct_ak, users["kabir"]) == 2

    # Kabir opens/marks up to msg_a -> still 1 unread (card_ak). Then marks up to card_ak -> 0.
    # Rewinding up_to_id=msg_a does not move cursor backwards.
    assert mark_conversation_read(conversation=direct_ak, user=users["kabir"], up_to_id=msg_a.pk) == msg_a.pk
    assert unread_count(direct_ak, users["kabir"]) == 1
    assert mark_conversation_read(conversation=direct_ak, user=users["kabir"]) == card_ak.pk
    assert unread_count(direct_ak, users["kabir"]) == 0
    assert mark_conversation_read(conversation=direct_ak, user=users["kabir"], up_to_id=msg_a.pk) == card_ak.pk

    # Later message in direct_ar puts direct_ar above direct_ak, while Pilot stays pinned at index 0.
    msg_r = post_conversation_message(conversation=direct_ar, sender=users["riya"], text="Hey Aman")
    pilot_note = post_pilot_card(conversation=pilot_aman, kind=Message.Kind.PILOT, text="History note")

    assert [m.pk for m in conversation_messages(direct_ak, limit=1)] == [card_ak.pk]
    assert [m.pk for m in conversation_messages_after(direct_ak, msg_a.pk)] == [card_ak.pk]

    entries = conversations_for_user(users["aman"])
    assert [e.conversation.pk for e in entries] == [pilot_aman.pk, direct_ar.pk, direct_ak.pk]
    assert entries[0].last_message.pk == pilot_note.pk
    assert entries[0].unread_count == 1
    assert entries[1].other_user == users["riya"]
    assert entries[1].last_message.pk == msg_r.pk
    assert entries[1].unread_count == 1
    assert entries[2].other_user == users["kabir"]
    assert entries[2].unread_count == 1


def test_conversation_db_target_constraints(users):
    group = create_group(user=users["aman"], name="Targets", display_name="Aman", payment_mode="demo")
    with pytest.raises(IntegrityError), transaction.atomic():
        Conversation.objects.create(kind=Conversation.Kind.GROUP, group=None, direct_key=None)
    with pytest.raises(IntegrityError), transaction.atomic():
        Conversation.objects.create(kind=Conversation.Kind.DIRECT, group=None, direct_key="")
    with pytest.raises(IntegrityError), transaction.atomic():
        Conversation.objects.create(kind=Conversation.Kind.PILOT, group=group, direct_key=None)
    with pytest.raises(IntegrityError), transaction.atomic():
        Conversation.objects.create(kind=Conversation.Kind.GROUP, group=group, direct_key=None)
