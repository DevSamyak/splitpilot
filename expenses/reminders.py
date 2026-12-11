from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from chat.models import ActivityLog, Group, Membership, Message
from chat.services import (
    get_or_create_direct_conversation,
    get_or_create_pilot_conversation,
    post_pilot_card,
)
from . import clock
from .models import Expense, ExpenseShare, ReminderLog
from .notify import _read_qr_bytes, format_ist_deadline
from .proposals import finalize_due_proposals
from .services import InvalidExpenseState, NotExpensePayer
from .splits import format_rupees


class DemoClockError(ValueError):
    """Raised when demo time simulation is invoked on an ineligible group or invalid step."""


class NotDemoOrganiser(ValueError):
    """Raised when someone other than the demo group's creator tries to control demo time."""


@dataclass(frozen=True)
class ReminderSummary:
    heads_up_sent: int = 0
    overdue_sent: int = 0
    escalations_sent: int = 0
    groups_checked: int = 0
    simulated_groups: int = 0

    @property
    def total_sent(self) -> int:
        return self.heads_up_sent + self.overdue_sent + self.escalations_sent


def _post_dm_reminder(
    *,
    expense: Expense,
    share: ExpenseShare,
    text: str,
    reminder_kind: str,
    dedupe_key: str,
    simulated: bool,
) -> Message:
    dm = get_or_create_direct_conversation(user_a=expense.payer.user, user_b=share.member.user)
    qr_bytes, qr_name = _read_qr_bytes(expense)
    attachment = ContentFile(qr_bytes, name=qr_name) if qr_bytes else None
    return post_pilot_card(
        conversation=dm,
        kind=Message.Kind.REMINDER,
        text=text[:500],
        payload={
            "expense_id": expense.pk,
            "share_id": share.pk,
            "group_id": expense.group_id,
            "payer_member_id": expense.payer_id,
            "debtor_member_id": share.member_id,
            "amount_paise": share.amount_paise,
            "title": expense.title,
            "due_at": expense.due_at.isoformat(),
            "reminder_kind": reminder_kind,
            "simulated": simulated,
        },
        attachment=attachment,
        dedupe_key=dedupe_key,
    )


@transaction.atomic
def _process_share_reminder(*, group_id: int, expense_id: int, share_id: int) -> str | None:
    """Lock Group -> Expense -> ExpenseShare -> ReminderLog -> Conversation and deliver at most one reminder."""
    locked_group = Group.objects.select_for_update().get(pk=group_id)
    locked_expense = (
        Expense.objects.select_for_update()
        .select_related("group", "payer", "payer__user")
        .get(pk=expense_id, group=locked_group)
    )
    locked_share = (
        ExpenseShare.objects.select_for_update()
        .select_related("member", "member__user")
        .get(pk=share_id, expense=locked_expense)
    )

    if locked_expense.status != Expense.Status.OPEN:
        return None
    if locked_share.status != ExpenseShare.Status.PENDING:
        return None
    if locked_share.member.user_id == locked_expense.payer.user_id:
        return None

    tz = clock.ist_timezone()
    current_now = clock.now(locked_group)
    current_date = clock.local_date(current_now)
    is_sim = clock.is_simulated(locked_group)
    due_ist = timezone.localtime(locked_expense.due_at, tz)
    lead_minutes = (
        locked_share.heads_up_minutes
        if locked_share.heads_up_minutes is not None
        else locked_expense.heads_up_minutes
    )
    if lead_minutes > 0:
        heads_up_start = due_ist - timedelta(minutes=lead_minutes)
        if current_now < heads_up_start:
            return None
    elif current_now < due_ist:
        return None

    logs = list(
        ReminderLog.objects.select_for_update()
        .filter(share=locked_share)
        .order_by("pk")
    )

    if current_now < due_ist:
        if any(log.kind == ReminderLog.Kind.HEADS_UP for log in logs):
            return None

        ReminderLog.objects.create(
            share=locked_share,
            sent_on=current_date,
            kind=ReminderLog.Kind.HEADS_UP,
        )
        due_time = due_ist.strftime("%H:%M")
        text = (
            f"{locked_share.member.display_name}, your {format_rupees(locked_share.amount_paise)} "
            f"{locked_expense.title} share is due to {locked_expense.payer.display_name} at {due_time} IST. "
            f"Please use {locked_expense.payer.display_name}'s QR below."
        )
        _post_dm_reminder(
            expense=locked_expense,
            share=locked_share,
            text=text,
            reminder_kind="heads_up",
            dedupe_key=f"rem:{locked_share.pk}:heads_up",
            simulated=is_sim,
        )
        ActivityLog.objects.create(
            group=locked_group,
            actor=None,
            action="reminder_sent",
            details={
                "expense_id": locked_expense.pk,
                "share_id": locked_share.pk,
                "member_id": locked_share.member_id,
                "kind": "heads_up",
                "sent_on": current_date.isoformat(),
                "simulated": is_sim,
            },
        )
        return "heads_up"

    overdue_logs = [log for log in logs if log.kind == ReminderLog.Kind.OVERDUE]
    if any(log.sent_on == current_date for log in overdue_logs):
        return None

    max_overdue_days = settings.REMINDER_MAX_OVERDUE_DAYS
    if len(overdue_logs) < max_overdue_days:
        ReminderLog.objects.create(
            share=locked_share,
            sent_on=current_date,
            kind=ReminderLog.Kind.OVERDUE,
        )
        due_label = format_ist_deadline(due_ist)
        text = (
            f"{locked_share.member.display_name}, your {format_rupees(locked_share.amount_paise)} "
            f"{locked_expense.title} share to {locked_expense.payer.display_name} "
            f"(due {due_label}) is overdue. Please use {locked_expense.payer.display_name}'s QR below."
        )
        _post_dm_reminder(
            expense=locked_expense,
            share=locked_share,
            text=text,
            reminder_kind="overdue",
            dedupe_key=f"rem:{locked_share.pk}:{current_date.isoformat()}",
            simulated=is_sim,
        )
        ActivityLog.objects.create(
            group=locked_group,
            actor=None,
            action="reminder_sent",
            details={
                "expense_id": locked_expense.pk,
                "share_id": locked_share.pk,
                "member_id": locked_share.member_id,
                "kind": "overdue",
                "sent_on": current_date.isoformat(),
                "simulated": is_sim,
            },
        )
        return "overdue"

    if any(log.kind == ReminderLog.Kind.ESCALATION for log in logs):
        return None

    ReminderLog.objects.create(
        share=locked_share,
        sent_on=current_date,
        kind=ReminderLog.Kind.ESCALATION,
    )
    pilot_conv = get_or_create_pilot_conversation(user=locked_expense.payer.user)
    post_pilot_card(
        conversation=pilot_conv,
        kind=Message.Kind.PILOT,
        text=(
            f"{locked_share.member.display_name} is still overdue on {format_rupees(locked_share.amount_paise)} "
            f"for {locked_expense.title} after {len(overdue_logs)} daily reminders. "
            f"You can follow up directly or waive the share."
        )[:500],
        payload={
            "event": "reminder_escalation",
            "expense_id": locked_expense.pk,
            "share_id": locked_share.pk,
            "group_id": locked_group.pk,
            "overdue_count": len(overdue_logs),
            "simulated": is_sim,
        },
        dedupe_key=f"rem:{locked_share.pk}:escalation",
    )
    ActivityLog.objects.create(
        group=locked_group,
        actor=None,
        action="reminder_escalated",
        details={
            "expense_id": locked_expense.pk,
            "share_id": locked_share.pk,
            "member_id": locked_share.member_id,
            "sent_on": current_date.isoformat(),
            "overdue_count": len(overdue_logs),
            "simulated": is_sim,
        },
    )
    return "escalation"


def send_reminders(*, group: Group | None = None) -> ReminderSummary:
    """Finalize due consent proposals, then inspect open pending shares and dispatch eligible reminders."""
    finalize_due_proposals(group=group)
    candidates = ExpenseShare.objects.filter(
        expense__status=Expense.Status.OPEN,
        status=ExpenseShare.Status.PENDING,
    )
    if group is not None:
        candidates = candidates.filter(expense__group=group)

    rows = list(
        candidates.values_list("expense__group_id", "expense_id", "pk").order_by(
            "expense__group_id", "expense_id", "pk"
        )
    )
    heads_up = 0
    overdue = 0
    escalations = 0
    checked_groups: set[int] = set()
    simulated_groups: set[int] = set()

    group_cache: dict[int, Group] = {}
    for gid, eid, sid in rows:
        checked_groups.add(gid)
        grp = group_cache.get(gid)
        if grp is None:
            grp = Group.objects.get(pk=gid)
            group_cache[gid] = grp
        if clock.is_simulated(grp):
            simulated_groups.add(gid)

        outcome = _process_share_reminder(group_id=gid, expense_id=eid, share_id=sid)
        if outcome == "heads_up":
            heads_up += 1
        elif outcome == "overdue":
            overdue += 1
        elif outcome == "escalation":
            escalations += 1

    return ReminderSummary(
        heads_up_sent=heads_up,
        overdue_sent=overdue,
        escalations_sent=escalations,
        groups_checked=len(checked_groups),
        simulated_groups=len(simulated_groups),
    )


@transaction.atomic
def send_manual_reminder(*, share: ExpenseShare, actor: Membership) -> Message:
    """Allow an expense payer to send one immediate direct-chat reminder for a pending share."""
    group_id = Expense.objects.values_list("group_id", flat=True).get(pk=share.expense_id)
    locked_group = Group.objects.select_for_update().get(pk=group_id)
    locked_expense = (
        Expense.objects.select_for_update()
        .select_related("group", "payer", "payer__user")
        .get(pk=share.expense_id, group=locked_group)
    )
    if actor.group_id != locked_expense.group_id or actor.pk != locked_expense.payer_id:
        raise NotExpensePayer("Only the expense payer can send a reminder.")
    if locked_expense.status != Expense.Status.OPEN:
        raise InvalidExpenseState("Cannot send reminders for a closed or cancelled expense.")

    locked_share = (
        ExpenseShare.objects.select_for_update()
        .select_related("member", "member__user")
        .get(pk=share.pk, expense=locked_expense)
    )
    if locked_share.status != ExpenseShare.Status.PENDING:
        raise InvalidExpenseState("Reminders can only be sent for pending shares.")

    is_sim = clock.is_simulated(locked_group)
    due_label = format_ist_deadline(locked_expense.due_at)
    text = (
        f"{locked_share.member.display_name}, gentle reminder from {locked_expense.payer.display_name}: "
        f"your {format_rupees(locked_share.amount_paise)} share for {locked_expense.title} is due {due_label}."
    )
    minute_bucket = timezone.now().strftime("%Y%m%d%H%M")
    msg = _post_dm_reminder(
        expense=locked_expense,
        share=locked_share,
        text=text,
        reminder_kind="manual",
        dedupe_key=f"rem:{locked_share.pk}:manual:{minute_bucket}",
        simulated=is_sim,
    )
    ActivityLog.objects.create(
        group=locked_group,
        actor=actor,
        action="manual_reminder_sent",
        details={
            "expense_id": locked_expense.pk,
            "share_id": locked_share.pk,
            "member_id": locked_share.member_id,
            "simulated": is_sim,
        },
    )
    return msg


def advance_demo_clock(*, group: Group, actor_user, step: str) -> tuple[datetime, ReminderSummary]:
    """Advance a demo group's simulated clock by 10 minutes or 1 day, then run reminders for that group."""
    deltas = {
        "10m": timedelta(minutes=10),
        "1d": timedelta(days=1),
    }
    delta = deltas.get(step)
    if delta is None:
        raise DemoClockError("Choose either +10 minutes or +1 day.")

    with transaction.atomic():
        locked_group = Group.objects.select_for_update().get(pk=group.pk)
        if locked_group.payment_mode != Group.PaymentMode.DEMO:
            raise DemoClockError("Demo time simulation is only available in demo groups.")
        if locked_group.created_by_id != actor_user.pk:
            raise NotDemoOrganiser("Only the demo group organiser can adjust demo time.")

        actor_member = Membership.objects.filter(group=locked_group, user=actor_user).first()
        current_now = clock.now(locked_group)
        new_now = timezone.localtime(current_now + delta, clock.ist_timezone())
        locked_group.simulated_now = new_now
        locked_group.simulated_today = new_now.date()
        locked_group.full_clean()
        locked_group.save(update_fields=["simulated_now", "simulated_today"])

        ActivityLog.objects.create(
            group=locked_group,
            actor=actor_member,
            action="demo_clock_advanced",
            details={
                "step": step,
                "simulated_now": new_now.isoformat(),
            },
        )

    summary = send_reminders(group=locked_group)
    return new_now, summary


@transaction.atomic
def reset_demo_clock(*, group: Group, actor_user) -> datetime:
    """Clear a demo group's simulated time and return it to the real wall clock."""
    locked_group = Group.objects.select_for_update().get(pk=group.pk)
    if locked_group.payment_mode != Group.PaymentMode.DEMO:
        raise DemoClockError("Demo time simulation is only available in demo groups.")
    if locked_group.created_by_id != actor_user.pk:
        raise NotDemoOrganiser("Only the demo group organiser can reset demo time.")

    actor_member = Membership.objects.filter(group=locked_group, user=actor_user).first()
    locked_group.simulated_now = None
    locked_group.simulated_today = None
    locked_group.full_clean()
    locked_group.save(update_fields=["simulated_now", "simulated_today"])

    ActivityLog.objects.create(
        group=locked_group,
        actor=actor_member,
        action="demo_clock_reset",
        details={},
    )
    return clock.now(locked_group)
