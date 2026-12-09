from django.db.models import QuerySet
from django.shortcuts import get_object_or_404

from accounts.models import User
from .models import Group, Membership


def groups_for_user(user: User) -> QuerySet[Group]:
    return Group.objects.filter(memberships__user=user).order_by("name", "pk")


def get_membership_or_404(user: User, group_id: int) -> Membership:
    return get_object_or_404(Membership.objects.select_related("group"), user=user, group_id=group_id)
