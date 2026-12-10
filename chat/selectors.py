from dataclasses import dataclass

from django.db.models import Count, Max, Q, QuerySet
from django.shortcuts import get_object_or_404

from accounts.models import User
from .models import Conversation, ConversationMember, Group, Membership, Message


@dataclass(frozen=True)
class ConversationSummary:
    """List projection for one conversation shown in the user's conversation sidebar."""

    conversation: Conversation
    membership: ConversationMember
    last_message: Message | None
    unread_count: int
    other_user: User | None = None


@dataclass(frozen=True)
class PersonContact:
    """Groupmate available to message from the People list."""

    user: User
    shared_groups: list[str]
    existing_conversation_id: int | None = None


def groups_for_user(user: User) -> QuerySet[Group]:
    return Group.objects.filter(memberships__user=user).order_by("name", "pk")


def get_membership_or_404(user: User, group_id: int) -> Membership:
    return get_object_or_404(Membership.objects.select_related("group"), user=user, group_id=group_id)


def conversation_for_user_or_404(user: User, conversation_id: int) -> Conversation:
    """Return the conversation only if the user belongs to it, otherwise 404."""
    return get_object_or_404(
        Conversation.objects.select_related("group"),
        pk=conversation_id,
        members__user=user,
    )


def group_conversation_or_404(user: User, group_id: int) -> tuple[Membership, Conversation]:
    """Resolve both Membership and the group's Conversation for a group member, otherwise 404."""
    member = get_membership_or_404(user, group_id)
    conv = get_object_or_404(
        Conversation.objects.select_related("group"),
        kind=Conversation.Kind.GROUP,
        group_id=member.group_id,
        members__user=user,
    )
    return member, conv


def messages(conversation: Conversation, limit: int = 50) -> list[Message]:
    """Return up to `limit` newest messages in chronological ID order."""
    newest_first = (
        Message.objects.filter(conversation=conversation)
        .select_related("sender")
        .order_by("-pk")[:limit]
    )
    return list(reversed(list(newest_first)))


def messages_after(conversation: Conversation, after_id: int) -> QuerySet[Message]:
    """Return messages in chronological ID order strictly after `after_id`."""
    return (
        Message.objects.filter(conversation=conversation, pk__gt=after_id)
        .select_related("sender")
        .order_by("pk")
    )


def unread_count(conversation: Conversation, user: User) -> int:
    """Count messages after the user's read cursor not sent by that user."""
    cm = (
        ConversationMember.objects.filter(conversation=conversation, user=user)
        .only("last_read_message_id")
        .first()
    )
    if cm is None:
        return 0
    return (
        Message.objects.filter(conversation=conversation, pk__gt=cm.last_read_message_id)
        .filter(Q(sender__isnull=True) | ~Q(sender_id=user.pk))
        .count()
    )


def conversations_for_user(user: User) -> list[ConversationSummary]:
    """Return the user's conversations with previews and unread counts, Pilot pinned first."""
    cms = list(
        ConversationMember.objects.filter(user=user)
        .select_related("conversation", "conversation__group")
        .annotate(latest_msg_id=Max("conversation__messages__id"))
    )
    if not cms:
        return []

    latest_ids = [cm.latest_msg_id for cm in cms if cm.latest_msg_id]
    last_msgs = (
        {
            msg.pk: msg
            for msg in Message.objects.filter(pk__in=latest_ids).select_related("sender")
        }
        if latest_ids
        else {}
    )

    needs_unread = [
        (cm.conversation_id, cm.last_read_message_id)
        for cm in cms
        if cm.latest_msg_id and cm.latest_msg_id > cm.last_read_message_id
    ]
    unread_map: dict[int, int] = {}
    if needs_unread:
        conv_filter = Q()
        for cid, seen_id in needs_unread:
            conv_filter |= Q(conversation_id=cid, pk__gt=seen_id)
        unread_rows = (
            Message.objects.filter(conv_filter)
            .filter(Q(sender__isnull=True) | ~Q(sender_id=user.pk))
            .values("conversation_id")
            .annotate(cnt=Count("pk"))
        )
        unread_map = {row["conversation_id"]: row["cnt"] for row in unread_rows}

    direct_ids = [cm.conversation_id for cm in cms if cm.conversation.kind == Conversation.Kind.DIRECT]
    other_users: dict[int, User] = {}
    if direct_ids:
        for peer in (
            ConversationMember.objects.filter(conversation_id__in=direct_ids)
            .exclude(user=user)
            .select_related("user")
        ):
            other_users[peer.conversation_id] = peer.user

    entries = [
        ConversationSummary(
            conversation=cm.conversation,
            membership=cm,
            last_message=last_msgs.get(cm.latest_msg_id) if cm.latest_msg_id else None,
            unread_count=unread_map.get(cm.conversation_id, 0),
            other_user=other_users.get(cm.conversation_id),
        )
        for cm in cms
    ]
    entries.sort(
        key=lambda item: (
            0 if item.conversation.kind == Conversation.Kind.PILOT else 1,
            -(item.last_message.pk if item.last_message else 0),
            -item.conversation.pk,
        )
    )
    return entries


def group_messages(group: Group, limit: int = 50) -> list[Message]:
    conv = Conversation.objects.filter(kind=Conversation.Kind.GROUP, group=group).first()
    if conv is None:
        return []
    return messages(conv, limit=limit)


def group_messages_after(group: Group, after_id: int) -> QuerySet[Message]:
    conv = Conversation.objects.filter(kind=Conversation.Kind.GROUP, group=group).first()
    if conv is None:
        return Message.objects.none()
    return messages_after(conv, after_id)


def direct_conversation_peer(conversation: Conversation, user: User) -> User | None:
    if conversation.kind != Conversation.Kind.DIRECT:
        return None
    peer_member = (
        ConversationMember.objects.filter(conversation=conversation)
        .exclude(user=user)
        .select_related("user")
        .first()
    )
    return peer_member.user if peer_member is not None else None


def display_names_for_conversation(conversation: Conversation) -> dict[int, str]:
    """Map participant user_id -> display name (group chat name when in a group, else User.first_name)."""
    if conversation.kind == Conversation.Kind.GROUP and conversation.group_id:
        return {
            m.user_id: m.display_name
            for m in Membership.objects.filter(group_id=conversation.group_id).only("user_id", "display_name")
        }
    return {
        cm.user_id: (cm.user.first_name or cm.user.username)
        for cm in ConversationMember.objects.filter(conversation=conversation).select_related("user")
    }


def people_for_user(user: User) -> list[PersonContact]:
    """List distinct groupmates across all groups `user` belongs to without eagerly creating DMs."""
    my_group_ids = list(
        Membership.objects.filter(user=user).values_list("group_id", flat=True)
    )
    if not my_group_ids:
        return []

    peers_by_id: dict[int, User] = {}
    groups_by_user_id: dict[int, list[str]] = {}
    for member in (
        Membership.objects.filter(group_id__in=my_group_ids)
        .exclude(user=user)
        .select_related("user", "group")
        .order_by("group__name", "pk")
    ):
        peers_by_id.setdefault(member.user_id, member.user)
        groups_by_user_id.setdefault(member.user_id, []).append(member.group.name)

    if not peers_by_id:
        return []

    direct_keys = {
        f"{min(user.pk, peer_id)}:{max(user.pk, peer_id)}": peer_id
        for peer_id in peers_by_id
    }
    existing_dm_by_peer: dict[int, int] = {}
    for conv in Conversation.objects.filter(
        kind=Conversation.Kind.DIRECT,
        direct_key__in=list(direct_keys.keys()),
    ).only("pk", "direct_key"):
        peer_id = direct_keys.get(conv.direct_key)
        if peer_id is not None:
            existing_dm_by_peer[peer_id] = conv.pk

    contacts = [
        PersonContact(
            user=peer_user,
            shared_groups=groups_by_user_id[peer_id],
            existing_conversation_id=existing_dm_by_peer.get(peer_id),
        )
        for peer_id, peer_user in peers_by_id.items()
    ]
    contacts.sort(key=lambda c: ((c.user.first_name or c.user.username).lower(), c.user.username.lower(), c.user.pk))
    return contacts


def chat_summary_for_user(user: User) -> dict[str, object]:
    """Lightweight unread counts across all of `user`'s conversations."""
    summaries = conversations_for_user(user)
    pilot_unread = sum(
        item.unread_count
        for item in summaries
        if item.conversation.kind == Conversation.Kind.PILOT
    )
    chat_unread = sum(
        item.unread_count
        for item in summaries
        if item.conversation.kind != Conversation.Kind.PILOT
    )
    return {
        "total_unread": pilot_unread + chat_unread,
        "pilot_unread": pilot_unread,
        "chat_unread": chat_unread,
        "conversations": [
            {"id": item.conversation.pk, "kind": item.conversation.kind, "unread": item.unread_count}
            for item in summaries
        ],
    }
