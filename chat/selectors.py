from django.db.models import QuerySet
from django.shortcuts import get_object_or_404

from accounts.models import User
from .models import Group, Membership, Message


def groups_for_user(user: User) -> QuerySet[Group]:
    return Group.objects.filter(memberships__user=user).order_by("name", "pk")


def get_membership_or_404(user: User, group_id: int) -> Membership:
    return get_object_or_404(Membership.objects.select_related("group"), user=user, group_id=group_id)


def group_messages(group: Group, limit: int = 50) -> list[Message]:
    newest_first = (
        Message.objects.filter(group=group, recipient__isnull=True)
        .select_related("author")
        .order_by("-pk")[:limit]
    )
    return list(reversed(list(newest_first)))


def group_messages_after(group: Group, after_id: int) -> QuerySet[Message]:
    return (
        Message.objects.filter(group=group, recipient__isnull=True, pk__gt=after_id)
        .select_related("author")
        .order_by("pk")
    )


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
