import re

from django.db import transaction
from django.db.models import Value
from django.db.models.functions import Lower

from accounts.models import User
from .models import ActivityLog, Group, Membership, Message

MAX_GROUP_MEMBERS = 12


class GroupFull(ValueError):
    pass


class DisplayNameTaken(ValueError):
    pass


@transaction.atomic
def create_group(*, user: User, name: str, display_name: str, payment_mode: str) -> Group:
    group = Group(name=name.strip(), payment_mode=payment_mode, created_by=user)
    group.full_clean()
    group.save()
    member = Membership(group=group, user=user, display_name=display_name.strip())
    member.full_clean()
    member.save()
    ActivityLog.objects.create(group=group, actor=member, action="group_created")
    return group


@transaction.atomic
def join_group(*, user: User, token: str, display_name: str) -> Membership:
    # All joins take the same group lock before checking its remaining places.
    group = Group.objects.select_for_update().get(invite_token=token)
    existing = group.memberships.filter(user=user).first()
    if existing:
        return existing
    if group.memberships.count() >= MAX_GROUP_MEMBERS:
        raise GroupFull("This group already has 12 members.")
    display_name = display_name.strip()
    if group.memberships.alias(chat_name=Lower("display_name")).filter(chat_name=Lower(Value(display_name))).exists():
        raise DisplayNameTaken("That chat name is taken in this group. Choose another.")
    member = Membership(group=group, user=user, display_name=display_name)
    member.full_clean()
    member.save()
    ActivityLog.objects.create(group=group, actor=member, action="member_joined")
    return member


class InvalidMessage(ValueError):
    pass


class InvalidUpiId(ValueError):
    pass


UPI_ID_RE = re.compile(r"^[A-Za-z0-9._-]{2,}@[A-Za-z0-9.-]{2,}$")


@transaction.atomic
def update_upi_id(*, member: Membership, upi_id: str) -> Membership:
    cleaned = upi_id.strip()
    if len(cleaned) > 100 or "\x00" in cleaned:
        raise InvalidUpiId("Enter a valid UPI ID (up to 100 characters), or leave it blank.")
    if cleaned and not UPI_ID_RE.fullmatch(cleaned):
        raise InvalidUpiId("Enter a valid UPI ID like name@bank, or leave it blank.")

    locked_member = Membership.objects.select_for_update().select_related("group").get(pk=member.pk)
    if locked_member.upi_id == cleaned:
        return locked_member

    locked_member.upi_id = cleaned
    locked_member.full_clean()
    locked_member.save()
    ActivityLog.objects.create(group=locked_member.group, actor=locked_member, action="member_upi_updated")
    return locked_member


@transaction.atomic
def post_message(*, group: Group, author: Membership, text: str) -> Message:
    text = text.strip()
    if not 1 <= len(text) <= 500 or "\x00" in text:
        raise InvalidMessage("Enter a message of 1 to 500 characters without null characters.")
    if author.group_id != group.pk:
        raise InvalidMessage("The author must belong to this group.")
    # A poll cursor follows IDs. Serialize inserts per group so a lower ID
    # cannot commit after another sender's higher ID has already been polled.
    Group.objects.select_for_update().only("pk").get(pk=group.pk)
    return Message.objects.create(group=group, author=author, text=text)
