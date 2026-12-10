from django.db import migrations
from django.db.models import Count


def backfill_conversations(apps, schema_editor) -> None:
    Group = apps.get_model("chat", "Group")
    Membership = apps.get_model("chat", "Membership")
    Conversation = apps.get_model("chat", "Conversation")
    ConversationMember = apps.get_model("chat", "ConversationMember")
    Message = apps.get_model("chat", "Message")
    Expense = apps.get_model("expenses", "Expense")
    ExpenseShare = apps.get_model("expenses", "ExpenseShare")

    total_before = Message.objects.count()
    counts_before = dict(Message.objects.values_list("group_id").annotate(cnt=Count("id")))
    human_counts_before = dict(
        Message.objects.filter(recipient_id__isnull=True).values_list("group_id").annotate(cnt=Count("id"))
    )

    group_convs = {}
    for group in Group.objects.order_by("id"):
        conv, _ = Conversation.objects.get_or_create(
            kind="group",
            group_id=group.id,
            defaults={"direct_key": None},
        )
        group_convs[group.id] = conv

    pilot_seen_by_user: dict[int, int] = {}
    for member in Membership.objects.order_by("id"):
        group_conv = group_convs[member.group_id]
        ConversationMember.objects.get_or_create(
            conversation=group_conv,
            user_id=member.user_id,
        )
        seen_id = member.pilot_last_seen_id or 0
        if seen_id > pilot_seen_by_user.get(member.user_id, 0):
            pilot_seen_by_user[member.user_id] = seen_id

    pilot_convs = {}
    direct_convs = {}

    def get_pilot_conv(user_id: int):
        conv = pilot_convs.get(user_id)
        if conv is not None:
            return conv
        existing_cm = (
            ConversationMember.objects.filter(user_id=user_id, conversation__kind="pilot")
            .select_related("conversation")
            .first()
        )
        if existing_cm is not None:
            conv = existing_cm.conversation
        else:
            conv = Conversation.objects.create(kind="pilot", group_id=None, direct_key=None)
            ConversationMember.objects.create(
                conversation=conv,
                user_id=user_id,
                last_read_message_id=pilot_seen_by_user.get(user_id, 0),
            )
        pilot_convs[user_id] = conv
        return conv

    def get_direct_conv(user_a_id: int, user_b_id: int):
        low_id, high_id = sorted((user_a_id, user_b_id))
        key = f"{low_id}:{high_id}"
        conv = direct_convs.get(key)
        if conv is not None:
            return conv
        conv, _ = Conversation.objects.get_or_create(
            direct_key=key,
            defaults={"kind": "direct", "group_id": None},
        )
        ConversationMember.objects.get_or_create(conversation=conv, user_id=low_id)
        ConversationMember.objects.get_or_create(conversation=conv, user_id=high_id)
        direct_convs[key] = conv
        return conv

    def resolve_payer_user_id(msg, payload: dict) -> int | None:
        share_id = payload.get("share_id")
        if isinstance(share_id, int) and not isinstance(share_id, bool):
            share = (
                ExpenseShare.objects.filter(
                    pk=share_id,
                    expense__group_id=msg.group_id,
                    member_id=msg.recipient_id,
                )
                .select_related("expense__payer")
                .first()
            )
            if share is not None:
                return share.expense.payer.user_id
        expense_id = payload.get("expense_id")
        if isinstance(expense_id, int) and not isinstance(expense_id, bool):
            expense = (
                Expense.objects.filter(pk=expense_id, group_id=msg.group_id)
                .select_related("payer")
                .first()
            )
            if expense is not None and expense.payer_id != msg.recipient_id:
                return expense.payer.user_id
        return None

    direct_pilot_kinds = {"payment_request", "reminder", "proof_result"}
    used_dedupe_keys: set[tuple[int, str]] = set()

    for msg in Message.objects.select_related("author", "recipient").order_by("id"):
        if msg.recipient_id is None:
            conv = group_convs[msg.group_id]
            sender_id = msg.author.user_id
            dedupe_key = ""
        else:
            recipient_user_id = msg.recipient.user_id
            payload = msg.payload if isinstance(msg.payload, dict) else {}
            dedupe_key = ""
            sender_id = None
            payer_user_id = (
                resolve_payer_user_id(msg, payload) if msg.kind in direct_pilot_kinds else None
            )
            if payer_user_id is not None and payer_user_id != recipient_user_id:
                conv = get_direct_conv(payer_user_id, recipient_user_id)
                share_id = payload.get("share_id")
                if (
                    msg.kind == "payment_request"
                    and isinstance(share_id, int)
                    and not isinstance(share_id, bool)
                ):
                    candidate = f"req:{share_id}"
                    if (conv.id, candidate) not in used_dedupe_keys:
                        used_dedupe_keys.add((conv.id, candidate))
                        dedupe_key = candidate
            else:
                conv = get_pilot_conv(recipient_user_id)

        msg.conversation_id = conv.id
        msg.sender_id = sender_id
        msg.dedupe_key = dedupe_key
        msg.save(update_fields=["conversation", "sender", "dedupe_key"])

    for user_id, seen_id in pilot_seen_by_user.items():
        if seen_id <= 0:
            continue
        pilot_conv = get_pilot_conv(user_id)
        cm = ConversationMember.objects.get(conversation=pilot_conv, user_id=user_id)
        if seen_id > cm.last_read_message_id:
            cm.last_read_message_id = seen_id
            cm.save(update_fields=["last_read_message_id"])

    if Message.objects.filter(conversation__isnull=True).exists():
        raise RuntimeError("Conversation backfill left messages without a conversation.")

    total_after = Message.objects.count()
    counts_after = dict(Message.objects.values_list("group_id").annotate(cnt=Count("id")))
    human_counts_after = dict(
        Message.objects.filter(conversation__kind="group").values_list("group_id").annotate(cnt=Count("id"))
    )
    if (
        total_before != total_after
        or counts_before != counts_after
        or human_counts_before != human_counts_after
    ):
        raise RuntimeError(
            f"Conversation backfill message count mismatch: "
            f"before={counts_before} after={counts_after}"
        )


def reverse_backfill_conversations(apps, schema_editor) -> None:
    Conversation = apps.get_model("chat", "Conversation")
    ConversationMember = apps.get_model("chat", "ConversationMember")
    Message = apps.get_model("chat", "Message")

    Message.objects.update(conversation=None, sender=None, dedupe_key="")
    ConversationMember.objects.all().delete()
    Conversation.objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ("chat", "0004_conversation_schema_additive"),
        ("expenses", "0005_preview_and_notify_tracking"),
    ]

    operations = [
        migrations.RunPython(backfill_conversations, reverse_backfill_conversations),
    ]
