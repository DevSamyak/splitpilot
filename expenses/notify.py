from django.db import transaction
from django.utils import timezone

from chat.models import ActivityLog, Group, Message
from chat.services import post_pilot_message
from .clock import ist_timezone
from .models import Expense, ExpenseShare
from .splits import format_rupees


def format_ist_deadline(instant) -> str:
    local_dt = timezone.localtime(instant, ist_timezone())
    return f"{local_dt.day} {local_dt.strftime('%b %Y, %H:%M')} IST"


def _build_payer_summary_text(expense: Expense, shares: list[ExpenseShare], due_label: str) -> str:
    parts = [f"{share.member.display_name} ({format_rupees(share.amount_paise)})" for share in shares]
    prefix = (
        f"Sent Pilot payment requests for {expense.title} "
        f"({format_rupees(expense.total_paise)}, due {due_label}): "
    )
    full_summary = prefix + ", ".join(parts) + "."
    if len(full_summary) <= 500:
        return full_summary
    return (
        f"Sent Pilot payment requests for {expense.title} "
        f"({format_rupees(expense.total_paise)} across {len(shares)} people, due {due_label})."
    )[:500]


@transaction.atomic
def send_initial_requests(expense: Expense) -> int:
    """Idempotently send private Pilot payment requests to debtors and confirmation to the payer."""
    Group.objects.select_for_update().only("pk").get(pk=expense.group_id)
    locked_expense = (
        Expense.objects.select_for_update()
        .select_related("group", "payer")
        .get(pk=expense.pk)
    )
    if locked_expense.status != Expense.Status.OPEN:
        return 0

    shares = list(locked_expense.shares.select_related("member").order_by("pk"))
    due_label = format_ist_deadline(locked_expense.due_at)
    now_ts = timezone.now()
    sent_count = 0

    for share in shares:
        if share.status != ExpenseShare.Status.PENDING:
            continue
        if share.initial_requested_at is not None:
            continue
        already_sent = Message.objects.filter(
            group=locked_expense.group,
            recipient=share.member,
            kind=Message.Kind.PAYMENT_REQUEST,
            payload__share_id=share.pk,
        ).exists()
        if already_sent:
            share.initial_requested_at = now_ts
            share.save(update_fields=["initial_requested_at"])
            continue

        req_text = (
            f"{locked_expense.payer.display_name} requested {format_rupees(share.amount_paise)} "
            f"for {locked_expense.title}. Pay by {due_label}."
        )[:500]
        post_pilot_message(
            group=locked_expense.group,
            recipient=share.member,
            kind=Message.Kind.PAYMENT_REQUEST,
            text=req_text,
            payload={"expense_id": locked_expense.pk, "share_id": share.pk},
        )
        share.initial_requested_at = now_ts
        share.save(update_fields=["initial_requested_at"])
        sent_count += 1

    if locked_expense.payer_notified_at is None:
        already_confirmed = Message.objects.filter(
            group=locked_expense.group,
            recipient=locked_expense.payer,
            kind=Message.Kind.EXPENSE_CARD,
            payload__expense_id=locked_expense.pk,
        ).exists()
        if not already_confirmed:
            summary_text = _build_payer_summary_text(locked_expense, shares, due_label)
            post_pilot_message(
                group=locked_expense.group,
                recipient=locked_expense.payer,
                kind=Message.Kind.EXPENSE_CARD,
                text=summary_text,
                payload={"expense_id": locked_expense.pk},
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
    """Idempotently send a private Pilot notice to the expense payer when a share is paid."""
    if share.status != ExpenseShare.Status.PAID or share.paid_at is None:
        return None

    paid_at_iso = share.paid_at.isoformat()
    if Message.objects.filter(
        group=share.expense.group,
        recipient=share.expense.payer,
        kind=Message.Kind.PILOT,
        payload__event="share_paid",
        payload__share_id=share.pk,
        payload__paid_at=paid_at_iso,
    ).exists():
        return None

    text = (
        f"{share.member.display_name} paid {format_rupees(share.amount_paise)} "
        f"via {share.get_paid_via_display()} for {share.expense.title}."
    )[:500]
    return post_pilot_message(
        group=share.expense.group,
        recipient=share.expense.payer,
        kind=Message.Kind.PILOT,
        text=text,
        payload={
            "event": "share_paid",
            "expense_id": share.expense_id,
            "share_id": share.pk,
            "via": share.paid_via,
            "paid_at": paid_at_iso,
        },
    )
