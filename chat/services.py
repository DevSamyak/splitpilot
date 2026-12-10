import re

from django.db import transaction
from django.db.models import Value
from django.db.models.functions import Lower

from accounts.models import User
from .models import ActivityLog, Conversation, ConversationMember, Group, Membership, Message
from .uploads import validate_image_upload

MAX_GROUP_MEMBERS = 12


class GroupFull(ValueError):
    pass


class DisplayNameTaken(ValueError):
    pass


class InvalidConversation(ValueError):
    pass


@transaction.atomic
def create_group_conversation(*, group: Group) -> Conversation:
    """Idempotently ensure one group Conversation and ConversationMembers for all members."""
    locked_group = Group.objects.select_for_update().get(pk=group.pk)
    conv = (
        Conversation.objects.select_for_update()
        .filter(kind=Conversation.Kind.GROUP, group=locked_group)
        .first()
    )
    if conv is None:
        conv = Conversation(kind=Conversation.Kind.GROUP, group=locked_group, direct_key=None)
        conv.full_clean()
        conv.save()
    existing_user_ids = set(conv.members.values_list("user_id", flat=True))
    for user_id in locked_group.memberships.order_by("pk").values_list("user_id", flat=True):
        if user_id not in existing_user_ids:
            cm = ConversationMember(conversation=conv, user_id=user_id)
            cm.full_clean()
            cm.save()
            existing_user_ids.add(user_id)
    return conv


@transaction.atomic
def get_or_create_direct_conversation(*, user_a: User, user_b: User) -> Conversation:
    """Idempotently get or create the unique two-user direct conversation."""
    if not user_a.pk or not user_b.pk:
        raise InvalidConversation("Direct conversation users must exist.")
    if user_a.pk == user_b.pk:
        raise InvalidConversation("Cannot create a direct conversation with yourself.")

    low_user, high_user = (user_a, user_b) if user_a.pk < user_b.pk else (user_b, user_a)
    direct_key = f"{low_user.pk}:{high_user.pk}"

    # Lock both User rows in ascending PK order so (a, b) and (b, a) serialize cleanly.
    locked_ids = list(
        User.objects.select_for_update()
        .filter(pk__in=[low_user.pk, high_user.pk])
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if len(locked_ids) != 2:
        raise InvalidConversation("Both users must exist.")

    conv = (
        Conversation.objects.select_for_update()
        .filter(kind=Conversation.Kind.DIRECT, direct_key=direct_key)
        .first()
    )
    if conv is None:
        conv = Conversation(kind=Conversation.Kind.DIRECT, group=None, direct_key=direct_key)
        conv.full_clean()
        conv.save()
    for uid in (low_user.pk, high_user.pk):
        if not conv.members.filter(user_id=uid).exists():
            cm = ConversationMember(conversation=conv, user_id=uid)
            cm.full_clean()
            cm.save()
    return conv


@transaction.atomic
def get_or_create_pilot_conversation(*, user: User) -> Conversation:
    """Idempotently get or create the user's single private Pilot conversation."""
    if not user.pk:
        raise InvalidConversation("Pilot conversation requires a saved user.")
    locked_user = User.objects.select_for_update().only("pk").get(pk=user.pk)
    conv = (
        Conversation.objects.select_for_update()
        .filter(kind=Conversation.Kind.PILOT, members__user_id=locked_user.pk)
        .first()
    )
    if conv is None:
        conv = Conversation(kind=Conversation.Kind.PILOT, group=None, direct_key=None)
        conv.full_clean()
        conv.save()
        cm = ConversationMember(conversation=conv, user_id=locked_user.pk)
        cm.full_clean()
        cm.save()
    return conv


@transaction.atomic
def create_group(*, user: User, name: str, display_name: str, payment_mode: str) -> Group:
    group = Group(name=name.strip(), payment_mode=payment_mode, created_by=user)
    group.full_clean()
    group.save()
    member = Membership(group=group, user=user, display_name=display_name.strip())
    member.full_clean()
    member.save()
    ActivityLog.objects.create(group=group, actor=member, action="group_created")
    create_group_conversation(group=group)
    return group


@transaction.atomic
def join_group(*, user: User, token: str, display_name: str) -> Membership:
    # All joins take the same group lock before checking its remaining places.
    group = Group.objects.select_for_update().get(invite_token=token)
    existing = group.memberships.filter(user=user).first()
    if existing:
        create_group_conversation(group=group)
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
    create_group_conversation(group=group)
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


def _clean_message_text(text: str) -> str:
    cleaned = text.strip()
    if not 1 <= len(cleaned) <= 500 or "\x00" in cleaned:
        raise InvalidMessage("Enter a message of 1 to 500 characters without null characters.")
    return cleaned


def _clean_dedupe_key(dedupe_key: str) -> str:
    cleaned = (dedupe_key or "").strip()
    if len(cleaned) > 128 or "\x00" in cleaned:
        raise InvalidMessage("Invalid message deduplication key.")
    return cleaned


@transaction.atomic
def post_conversation_message(
    *,
    conversation: Conversation,
    sender: User,
    text: str,
    kind: str = Message.Kind.TEXT,
    payload: dict | None = None,
    attachment=None,
    dedupe_key: str = "",
) -> Message:
    """Post a human-authored message into a conversation, locking only that Conversation row."""
    cleaned_text = _clean_message_text(text)
    cleaned_key = _clean_dedupe_key(dedupe_key)
    if kind not in {Message.Kind.TEXT, Message.Kind.PROOF}:
        raise InvalidMessage("Unsupported human message kind.")
    if payload is not None and not isinstance(payload, dict):
        raise InvalidMessage("Message payload must be a mapping.")

    # Never lock Group after Conversation: only the target Conversation row is locked here.
    locked_conv = Conversation.objects.select_for_update().get(pk=conversation.pk)
    if not locked_conv.members.filter(user=sender).exists():
        raise InvalidMessage("The sender must belong to this conversation.")
    if locked_conv.kind == Conversation.Kind.GROUP and kind != Message.Kind.TEXT:
        raise InvalidMessage("Group conversations only allow text messages.")
    if kind == Message.Kind.PROOF and locked_conv.kind != Conversation.Kind.DIRECT:
        raise InvalidMessage("Proof messages are allowed only in direct conversations.")

    if cleaned_key:
        existing = locked_conv.messages.filter(dedupe_key=cleaned_key).first()
        if existing is not None:
            return existing

    attachment_file = validate_image_upload(attachment).content_file if attachment is not None else None
    author_member = None
    group_id = None
    if locked_conv.kind == Conversation.Kind.GROUP and locked_conv.group_id:
        group_id = locked_conv.group_id
        author_member = Membership.objects.filter(group_id=group_id, user=sender).first()

    message = Message(
        conversation=locked_conv,
        sender=sender,
        dedupe_key=cleaned_key,
        group_id=group_id,
        author=author_member,
        recipient=None,
        kind=kind,
        payload=dict(payload or {}),
        attachment=attachment_file,
        text=cleaned_text,
    )
    message.full_clean()
    message.save()
    return message


@transaction.atomic
def post_pilot_card(
    *,
    conversation: Conversation,
    kind: str = Message.Kind.PILOT,
    text: str,
    payload: dict | None = None,
    attachment=None,
    dedupe_key: str = "",
) -> Message:
    """Idempotently post a Pilot message/card into a direct or pilot conversation."""
    cleaned_text = _clean_message_text(text)
    cleaned_key = _clean_dedupe_key(dedupe_key)
    if kind not in Message.PILOT_KINDS:
        raise InvalidMessage("Unsupported Pilot message kind.")
    if payload is not None and not isinstance(payload, dict):
        raise InvalidMessage("Message payload must be a mapping.")

    # Never lock Group after Conversation: only the target Conversation row is locked here.
    locked_conv = Conversation.objects.select_for_update().get(pk=conversation.pk)
    if locked_conv.kind == Conversation.Kind.GROUP:
        raise InvalidMessage("Pilot messages cannot be posted in a group conversation.")
    if locked_conv.kind not in {Conversation.Kind.DIRECT, Conversation.Kind.PILOT}:
        raise InvalidMessage("Unsupported conversation kind for Pilot message.")

    if cleaned_key:
        existing = locked_conv.messages.filter(dedupe_key=cleaned_key).first()
        if existing is not None:
            return existing

    attachment_file = validate_image_upload(attachment).content_file if attachment is not None else None
    message = Message(
        conversation=locked_conv,
        sender=None,
        dedupe_key=cleaned_key,
        group=None,
        author=None,
        recipient=None,
        kind=kind,
        payload=dict(payload or {}),
        attachment=attachment_file,
        text=cleaned_text,
    )
    message.full_clean()
    message.save()
    return message


@transaction.atomic
def mark_conversation_read(*, conversation: Conversation, user: User, up_to_id: int | None = None) -> int:
    """Advance ConversationMember.last_read_message_id monotonically up to seen messages."""
    locked = (
        ConversationMember.objects.select_for_update()
        .filter(conversation=conversation, user=user)
        .first()
    )
    if locked is None:
        raise InvalidConversation("User is not a member of this conversation.")
    qs = Message.objects.filter(conversation_id=locked.conversation_id)
    if up_to_id is not None:
        qs = qs.filter(pk__lte=max(0, int(up_to_id)))
    latest_id = qs.order_by("-pk").values_list("pk", flat=True).first() or 0
    if latest_id > locked.last_read_message_id:
        locked.last_read_message_id = latest_id
        locked.full_clean()
        locked.save(update_fields=["last_read_message_id"])
    return locked.last_read_message_id


@transaction.atomic
def post_message(*, group: Group, author: Membership, text: str) -> Message:
    if author.group_id != group.pk:
        raise InvalidMessage("The author must belong to this group.")
    conv = Conversation.objects.filter(kind=Conversation.Kind.GROUP, group=group).first()
    if conv is None:
        conv = create_group_conversation(group=group)
    return post_conversation_message(conversation=conv, sender=author.user, text=text)


def _resolve_legacy_pilot_conversation(
    *,
    group: Group,
    recipient: Membership,
    kind: str,
    payload: dict,
) -> Conversation:
    """Route temporary Phase 5A Pilot inbox writes to direct or pilot conversations."""
    from django.apps import apps

    if kind in {Message.Kind.PAYMENT_REQUEST, Message.Kind.REMINDER, Message.Kind.PROOF_RESULT}:
        share_id = payload.get("share_id")
        if isinstance(share_id, int) and not isinstance(share_id, bool):
            ExpenseShare = apps.get_model("expenses", "ExpenseShare")
            share = (
                ExpenseShare.objects.filter(pk=share_id, expense__group_id=group.pk, member_id=recipient.pk)
                .select_related("expense__payer__user")
                .first()
            )
            if share is not None and share.expense.payer.user_id != recipient.user_id:
                return get_or_create_direct_conversation(
                    user_a=share.expense.payer.user,
                    user_b=recipient.user,
                )
        expense_id = payload.get("expense_id")
        if isinstance(expense_id, int) and not isinstance(expense_id, bool):
            Expense = apps.get_model("expenses", "Expense")
            expense = (
                Expense.objects.filter(pk=expense_id, group_id=group.pk)
                .select_related("payer__user")
                .first()
            )
            if expense is not None and expense.payer.user_id != recipient.user_id:
                return get_or_create_direct_conversation(
                    user_a=expense.payer.user,
                    user_b=recipient.user,
                )
    return get_or_create_pilot_conversation(user=recipient.user)


@transaction.atomic
def post_pilot_message(
    *,
    group: Group,
    recipient: Membership,
    kind: str = Message.Kind.PILOT,
    text: str,
    payload: dict | None = None,
    attachment=None,
) -> Message:
    """Temporary Phase 5A compatibility writer for the Pilot inbox over Conversations."""
    cleaned_text = _clean_message_text(text)
    if recipient.group_id != group.pk:
        raise InvalidMessage("The recipient must belong to this group.")
    if kind not in Message.PILOT_KINDS:
        raise InvalidMessage("Unsupported Pilot message kind.")
    if payload is not None and not isinstance(payload, dict):
        raise InvalidMessage("Message payload must be a mapping.")

    payload_dict = dict(payload or {})
    conv = _resolve_legacy_pilot_conversation(
        group=group,
        recipient=recipient,
        kind=kind,
        payload=payload_dict,
    )
    attachment_file = validate_image_upload(attachment).content_file if attachment is not None else None

    locked_conv = Conversation.objects.select_for_update().get(pk=conv.pk)
    message = Message(
        conversation=locked_conv,
        sender=None,
        dedupe_key="",
        group=group,
        author=None,
        recipient=recipient,
        kind=kind,
        text=cleaned_text,
        payload=payload_dict,
        attachment=attachment_file,
    )
    message.full_clean()
    message.save()
    return message


@transaction.atomic
def mark_pilot_inbox_seen(*, member: Membership, up_to_id: int | None = None) -> int:
    """Advance member.pilot_last_seen_id monotonically up to seen inbox messages."""
    locked = Membership.objects.select_for_update().only("pk", "group_id", "pilot_last_seen_id").get(pk=member.pk)
    qs = Message.objects.filter(group_id=locked.group_id, recipient=locked)
    if up_to_id is not None:
        qs = qs.filter(pk__lte=max(0, int(up_to_id)))
    latest_id = qs.order_by("-pk").values_list("pk", flat=True).first() or 0
    if latest_id > locked.pilot_last_seen_id:
        locked.pilot_last_seen_id = latest_id
        locked.full_clean()
        locked.save(update_fields=["pilot_last_seen_id"])
    return locked.pilot_last_seen_id
