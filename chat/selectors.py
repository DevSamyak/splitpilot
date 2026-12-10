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
    has_overdue: bool = False
    has_payment_due: bool = False
    peer_net_paise: int = 0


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

    # Live payment due / overdue indicators across groups & peers without hardcoding status in Message.
    from expenses.clock import now as group_now
    from expenses.models import Expense, ExpenseShare

    group_overdue: set[int] = set()
    group_due: set[int] = set()
    peer_overdue: set[int] = set()
    peer_net_paise: dict[int, int] = {}
    peer_has_due: set[int] = set()
    group_now_cache: dict[int, object] = {}

    open_shares = (
        ExpenseShare.objects.filter(
            expense__status=Expense.Status.OPEN,
            status__in=[ExpenseShare.Status.PENDING, ExpenseShare.Status.AWAITING_REVIEW],
        )
        .filter(Q(member__user=user) | Q(expense__payer__user=user))
        .select_related("expense", "expense__group", "expense__payer", "member")
    )
    for share in open_shares:
        gid = share.expense.group_id
        if gid not in group_now_cache:
            group_now_cache[gid] = group_now(share.expense.group)
        is_overdue = share.is_overdue(group_now_cache[gid])
        group_due.add(gid)
        if is_overdue:
            group_overdue.add(gid)

        if share.expense.payer.user_id == user.pk:
            peer_uid = share.member.user_id
            peer_net_paise[peer_uid] = peer_net_paise.get(peer_uid, 0) + share.amount_paise
        else:
            peer_uid = share.expense.payer.user_id
            peer_net_paise[peer_uid] = peer_net_paise.get(peer_uid, 0) - share.amount_paise
        peer_has_due.add(peer_uid)
        if is_overdue:
            peer_overdue.add(peer_uid)

    entries = []
    for cm in cms:
        conv = cm.conversation
        peer_user = other_users.get(cm.conversation_id)
        if conv.kind == Conversation.Kind.GROUP and conv.group_id:
            conv_overdue = conv.group_id in group_overdue
            conv_due = conv.group_id in group_due
            net_paise = 0
        elif conv.kind == Conversation.Kind.DIRECT and peer_user is not None:
            conv_overdue = peer_user.pk in peer_overdue
            conv_due = peer_user.pk in peer_has_due
            net_paise = peer_net_paise.get(peer_user.pk, 0)
        else:
            conv_overdue = bool(peer_overdue)
            conv_due = bool(peer_has_due)
            net_paise = 0

        entries.append(
            ConversationSummary(
                conversation=conv,
                membership=cm,
                last_message=last_msgs.get(cm.latest_msg_id) if cm.latest_msg_id else None,
                unread_count=unread_map.get(cm.conversation_id, 0),
                other_user=peer_user,
                has_overdue=conv_overdue,
                has_payment_due=conv_due,
                peer_net_paise=net_paise,
            )
        )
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


def direct_peer_read_and_subtitle(conversation: Conversation, user: User) -> tuple[int, str]:
    """Return peer's read cursor plus a compact relationship/balance subtitle for direct chat headers."""
    if conversation.kind != Conversation.Kind.DIRECT:
        return 0, ""
    peer_cm = (
        ConversationMember.objects.filter(conversation=conversation)
        .exclude(user=user)
        .select_related("user")
        .first()
    )
    if peer_cm is None:
        return 0, ""

    shared_groups = list(
        Membership.objects.filter(user=user, group__memberships__user_id=peer_cm.user_id)
        .select_related("group")
        .order_by("group__name")
        .values_list("group__name", flat=True)
    )

    from expenses.models import Expense, ExpenseShare
    from expenses.splits import format_rupees

    net_paise = 0
    for share in (
        ExpenseShare.objects.filter(
            expense__status=Expense.Status.OPEN,
            status__in=[ExpenseShare.Status.PENDING, ExpenseShare.Status.AWAITING_REVIEW],
        )
        .filter(
            Q(expense__payer__user=user, member__user_id=peer_cm.user_id)
            | Q(expense__payer__user_id=peer_cm.user_id, member__user=user)
        )
        .select_related("expense__payer")
    ):
        if share.expense.payer.user_id == user.pk:
            net_paise += share.amount_paise
        else:
            net_paise -= share.amount_paise

    parts: list[str] = []
    if shared_groups:
        parts.append(f"via {shared_groups[0]}" + (f" +{len(shared_groups) - 1}" if len(shared_groups) > 1 else ""))
    if net_paise > 0:
        parts.append(f"owes you {format_rupees(net_paise)}")
    elif net_paise < 0:
        parts.append(f"you owe {format_rupees(-net_paise)}")
    return peer_cm.last_read_message_id, " · ".join(parts)


def annotate_thread_messages(
    msg_list: list[Message],
    *,
    viewer_id: int,
    peer_last_read_id: int = 0,
    is_direct: bool = False,
) -> list[Message]:
    """Attach day-separator labels, consecutive-sender grouping flags, and direct read receipts."""
    from django.utils import timezone
    from expenses.clock import ist_timezone

    ist = ist_timezone()
    today_date = timezone.localtime(timezone.now(), ist).date()
    plain_kinds = {Message.Kind.TEXT, Message.Kind.PILOT}

    prev_date = None
    prev_msg = None
    for idx, msg in enumerate(msg_list):
        local_dt = timezone.localtime(msg.created_at, ist)
        msg_date = local_dt.date()
        if msg_date != prev_date:
            diff_days = (today_date - msg_date).days
            if diff_days == 0:
                msg.day_label = "Today"
            elif diff_days == 1:
                msg.day_label = "Yesterday"
            else:
                msg.day_label = f"{local_dt.day} {local_dt.strftime('%b')}"
            prev_date = msg_date
        else:
            msg.day_label = ""

        can_group_with_prev = (
            prev_msg is not None
            and msg.day_label == ""
            and msg.sender_id == prev_msg.sender_id
            and msg.kind in plain_kinds
            and prev_msg.kind in plain_kinds
            and (msg.created_at - prev_msg.created_at).total_seconds() <= 120
        )
        msg.grouped_with_prev = can_group_with_prev
        if can_group_with_prev and prev_msg is not None:
            prev_msg.grouped_with_next = True
        msg.grouped_with_next = False
        msg.show_receipt = is_direct and msg.sender_id == viewer_id
        msg.is_seen_by_peer = bool(
            msg.show_receipt and peer_last_read_id > 0 and msg.pk <= peer_last_read_id
        )
        prev_msg = msg

    return msg_list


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
