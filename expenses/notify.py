from pathlib import Path

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from chat.models import ActivityLog, Group, Message
from chat.services import (
    get_or_create_direct_conversation,
    get_or_create_pilot_conversation,
    post_conversation_message,
    post_pilot_card,
)
from .clock import ist_timezone
from .models import Expense, ExpenseShare, PaymentProof
from .splits import format_rupees


def format_ist_deadline(instant) -> str:
    local_dt = timezone.localtime(instant, ist_timezone())
    return f"{local_dt.day} {local_dt.strftime('%b %Y, %H:%M')} IST"


def _join_names(names: list[str]) -> str:
    if not names:
        return "members"
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return ", ".join(names[:-1]) + f", and {names[-1]}"


def _build_payer_pilot_summary(expense: Expense, shares: list[ExpenseShare]) -> str:
    requested_paise = sum(share.amount_paise for share in shares)
    names = _join_names([share.member.display_name for share in shares])
    full_summary = (
        f"You requested {format_rupees(requested_paise)} from {names} "
        f"for {expense.title} ({expense.group.name})."
    )
    if len(full_summary) <= 500:
        return full_summary
    return (
        f"You requested {format_rupees(requested_paise)} from {len(shares)} people "
        f"for {expense.title} ({expense.group.name})."
    )[:500]


def _read_qr_bytes(expense: Expense) -> tuple[bytes | None, str]:
    qr_field = expense.qr_image
    if not qr_field or not getattr(qr_field, "name", ""):
        return None, ""
    try:
        if not qr_field.storage.exists(qr_field.name):
            return None, ""
        with qr_field.open("rb") as handle:
            raw = handle.read()
    except OSError:
        return None, ""
    if not raw:
        return None, ""
    filename = Path(qr_field.name).name or "qr.png"
    return raw, filename


@transaction.atomic
def send_initial_requests(expense: Expense) -> int:
    """Idempotently post payment requests in debtor-payer DMs and one summary in the payer's Pilot thread."""
    Group.objects.select_for_update().only("pk").get(pk=expense.group_id)
    locked_expense = (
        Expense.objects.select_for_update()
        .select_related("group", "payer", "payer__user")
        .get(pk=expense.pk)
    )
    if locked_expense.status != Expense.Status.OPEN:
        return 0

    shares = list(locked_expense.shares.select_related("member", "member__user").order_by("pk"))
    due_label = format_ist_deadline(locked_expense.due_at)
    now_ts = timezone.now()
    qr_bytes, qr_name = _read_qr_bytes(locked_expense)
    sent_count = 0

    for share in shares:
        if share.status != ExpenseShare.Status.PENDING:
            continue
        if share.initial_requested_at is not None:
            continue
        if share.member.user_id == locked_expense.payer.user_id:
            continue

        dm = get_or_create_direct_conversation(
            user_a=locked_expense.payer.user,
            user_b=share.member.user,
        )
        dedupe_key = f"req:{share.pk}"
        if not Message.objects.filter(conversation=dm, dedupe_key=dedupe_key).exists():
            req_text = (
                f"{locked_expense.payer.display_name} requested {format_rupees(share.amount_paise)} "
                f"for {locked_expense.title}. Pay by {due_label}."
            )[:500]
            attachment = ContentFile(qr_bytes, name=qr_name) if qr_bytes else None
            post_pilot_card(
                conversation=dm,
                kind=Message.Kind.PAYMENT_REQUEST,
                text=req_text,
                payload={
                    "expense_id": locked_expense.pk,
                    "share_id": share.pk,
                    "group_id": locked_expense.group_id,
                    "payer_member_id": locked_expense.payer_id,
                    "debtor_member_id": share.member_id,
                    "amount_paise": share.amount_paise,
                    "title": locked_expense.title,
                    "due_at": locked_expense.due_at.isoformat(),
                },
                attachment=attachment,
                dedupe_key=dedupe_key,
            )
            sent_count += 1
        share.initial_requested_at = now_ts
        share.save(update_fields=["initial_requested_at"])

    if locked_expense.payer_notified_at is None:
        pilot_conv = get_or_create_pilot_conversation(user=locked_expense.payer.user)
        summary_key = f"exp:{locked_expense.pk}:requested"
        if not Message.objects.filter(conversation=pilot_conv, dedupe_key=summary_key).exists():
            summary_text = _build_payer_pilot_summary(locked_expense, shares)
            post_pilot_card(
                conversation=pilot_conv,
                kind=Message.Kind.PILOT,
                text=summary_text,
                payload={
                    "event": "expense_requested",
                    "expense_id": locked_expense.pk,
                    "group_id": locked_expense.group_id,
                    "requested_paise": sum(share.amount_paise for share in shares),
                    "debtor_names": [share.member.display_name for share in shares],
                },
                dedupe_key=summary_key,
            )
            sent_count += 1
        locked_expense.payer_notified_at = now_ts
        locked_expense.save(update_fields=["payer_notified_at"])

    if sent_count > 0:
        ActivityLog.objects.create(
            group=locked_expense.group,
            actor=locked_expense.payer,
            action="payment_requests_sent",
            details={"expense_id": locked_expense.pk, "messages_sent": sent_count},
        )
    return sent_count


@transaction.atomic
def notify_share_paid(*, share: ExpenseShare) -> Message | None:
    """Idempotently post a DM payment receipt, a payer Pilot history event, and a settled notice if complete."""
    if share.status != ExpenseShare.Status.PAID or share.paid_at is None:
        return None

    outcome = "razorpay" if share.paid_via == ExpenseShare.PaidVia.RAZORPAY else "confirmed"
    paid_at_iso = share.paid_at.isoformat()
    if outcome == "razorpay":
        text = (
            f"{share.member.display_name} paid {format_rupees(share.amount_paise)} "
            f"via Razorpay for {share.expense.title}."
        )[:500]
    else:
        text = (
            f"{share.expense.payer.display_name} confirmed {format_rupees(share.amount_paise)} "
            f"from {share.member.display_name} for {share.expense.title}."
        )[:500]

    payload = {
        "event": "share_paid",
        "outcome": outcome,
        "expense_id": share.expense_id,
        "share_id": share.pk,
        "group_id": share.expense.group_id,
        "via": share.paid_via,
        "paid_at": paid_at_iso,
    }

    receipt_msg = None
    if share.member.user_id != share.expense.payer.user_id:
        dm = get_or_create_direct_conversation(
            user_a=share.expense.payer.user,
            user_b=share.member.user,
        )
        receipt_msg = post_pilot_card(
            conversation=dm,
            kind=Message.Kind.PROOF_RESULT,
            text=text,
            payload=payload,
            dedupe_key=f"paid:{share.pk}",
        )

    pilot_conv = get_or_create_pilot_conversation(user=share.expense.payer.user)
    post_pilot_card(
        conversation=pilot_conv,
        kind=Message.Kind.PILOT,
        text=text,
        payload=payload,
        dedupe_key=f"pilot:paid:{share.pk}",
    )

    if share.expense.status == Expense.Status.SETTLED:
        post_pilot_card(
            conversation=pilot_conv,
            kind=Message.Kind.PILOT,
            text=(
                f"Everyone paid for {share.expense.title} "
                f"({format_rupees(share.expense.total_paise)})."
            )[:500],
            payload={
                "event": "expense_settled",
                "expense_id": share.expense_id,
                "group_id": share.expense.group_id,
            },
            dedupe_key=f"settled:{share.expense_id}",
        )

    return receipt_msg


@transaction.atomic
def notify_proof_submitted(*, proof: PaymentProof) -> tuple[Message | None, Message | None]:
    """Post a proof card into the debtor-payer DM and a Needs-you notice in the payer's Pilot thread."""
    share = proof.share
    expense = share.expense
    debtor = share.member
    payer = expense.payer

    dm_msg = None
    if debtor.user_id != payer.user_id:
        dm = get_or_create_direct_conversation(user_a=payer.user, user_b=debtor.user)
        dm_text = (
            f"{debtor.display_name} uploaded a payment screenshot for "
            f"{expense.title} ({format_rupees(share.amount_paise)})."
        )
        if proof.note:
            dm_text = f"{dm_text} Note: {proof.note}"
        dm_msg = post_conversation_message(
            conversation=dm,
            sender=debtor.user,
            kind=Message.Kind.PROOF,
            text=dm_text[:500],
            payload={
                "event": "proof_submitted",
                "expense_id": expense.pk,
                "share_id": share.pk,
                "proof_id": proof.pk,
                "group_id": expense.group_id,
            },
            dedupe_key=f"proof:{proof.pk}",
        )

    pilot_conv = get_or_create_pilot_conversation(user=payer.user)
    pilot_msg = post_pilot_card(
        conversation=pilot_conv,
        kind=Message.Kind.PILOT,
        text=(
            f"{debtor.display_name} uploaded a screenshot for "
            f"{expense.title} ({format_rupees(share.amount_paise)}). Confirm or reject in direct chat."
        )[:500],
        payload={
            "event": "proof_submitted",
            "expense_id": expense.pk,
            "share_id": share.pk,
            "proof_id": proof.pk,
            "group_id": expense.group_id,
        },
        dedupe_key=f"pilot:proof:{proof.pk}",
    )
    return dm_msg, pilot_msg


@transaction.atomic
def notify_proof_rejected(*, proof: PaymentProof, reason: str) -> Message | None:
    """Post an idempotent Pilot proof_result rejection notice into the debtor-payer direct chat."""
    share = proof.share
    expense = share.expense
    debtor = share.member
    payer = expense.payer
    if debtor.user_id == payer.user_id:
        return None

    dm = get_or_create_direct_conversation(user_a=payer.user, user_b=debtor.user)
    text = (
        f"{payer.display_name} rejected the screenshot for {expense.title}: {reason}"
    )[:500]
    return post_pilot_card(
        conversation=dm,
        kind=Message.Kind.PROOF_RESULT,
        text=text,
        payload={
            "event": "proof_rejected",
            "outcome": "rejected",
            "expense_id": expense.pk,
            "share_id": share.pk,
            "proof_id": proof.pk,
            "group_id": expense.group_id,
            "reason": reason,
        },
        dedupe_key=f"proof_res:{proof.pk}:rejected",
    )
