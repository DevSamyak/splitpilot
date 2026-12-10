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
        .select_related("sender", "author", "recipient")
        .order_by("-pk")[:limit]
    )
    return list(reversed(list(newest_first)))


def messages_after(conversation: Conversation, after_id: int) -> QuerySet[Message]:
    """Return messages in chronological ID order strictly after `after_id`."""
    return (
        Message.objects.filter(conversation=conversation, pk__gt=after_id)
        .select_related("sender", "author", "recipient")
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
            for msg in Message.objects.filter(pk__in=latest_ids).select_related("sender", "author")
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


def pilot_inbox(member: Membership, limit: int = 50) -> list[Message]:
    newest_first = (
        Message.objects.filter(group_id=member.group_id, recipient=member)
        .select_related("author", "recipient")
        .order_by("-pk")[:limit]
    )
    return list(reversed(list(newest_first)))


def pilot_inbox_after(member: Membership, after_id: int) -> QuerySet[Message]:
    return (
        Message.objects.filter(group_id=member.group_id, recipient=member, pk__gt=after_id)
        .select_related("author", "recipient")
        .order_by("pk")
    )


def pilot_unread_count(member: Membership) -> int:
    return Message.objects.filter(
        group_id=member.group_id,
        recipient=member,
        pk__gt=member.pilot_last_seen_id,
    ).count()
