from django.db.models import QuerySet
from django.shortcuts import get_object_or_404

from accounts.models import User
from .models import Group, Membership, Message


def groups_for_user(user: User) -> QuerySet[Group]:
    return Group.objects.filter(memberships__user=user).order_by("name", "pk")


def get_membership_or_404(user: User, group_id: int) -> Membership:
    return get_object_or_404(Membership.objects.select_related("group"), user=user, group_id=group_id)


def recent_messages(group: Group, limit: int = 50) -> list[Message]:
    newest_first = Message.objects.filter(group=group).select_related("author").order_by("-pk")[:limit]
    return list(reversed(list(newest_first)))


def messages_after(group: Group, after_id: int) -> QuerySet[Message]:
    return Message.objects.filter(group=group, pk__gt=after_id).select_related("author").order_by("pk")
