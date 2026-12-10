from collections.abc import Iterable, Mapping
from datetime import date, datetime
from urllib.parse import quote

from django.db import transaction
from django.utils import timezone

from chat.models import ActivityLog, Group, Membership
from .clock import today as group_today
from .models import Expense, ExpenseShare
from .splits import InvalidSplit, equal_split, validate_custom_split
from .uploads import validate_and_inspect_qr


class InvalidExpense(ValueError):
    """Raised when an expense request fails domain validation."""


class NotExpensePayer(ValueError):
    """Raised when a non-payer attempts a payer-only expense action."""


class InvalidExpenseState(ValueError):
    """Raised when an expense or share state transition is not permitted."""


def build_upi_uri(*, upi_id: str, display_name: str) -> str:
    cleaned = upi_id.strip()
    if not cleaned:
        return ""
    pa = quote(cleaned, safe="@._-")
    pn = quote(display_name.strip() or "Member", safe="")
    return f"upi://pay?pa={pa}&pn={pn}"[:500]


@transaction.atomic
def create_expense(
    *,
    group: Group,
    payer: Membership,
    title: str,
    total_paise: int,
    deadline: date,
    participant_ids: Iterable[int],
    split_mode: str,
    include_payer: bool = True,
    payer_share_paise: int | None = None,
    custom_amounts: Mapping[int, int] | None = None,
    qr_file=None,
) -> Expense:
    """Create an expense and debtor shares deterministically in one transaction."""
    locked_group = Group.objects.select_for_update().get(pk=group.pk)

    try:
        locked_payer = Membership.objects.select_for_update().get(pk=payer.pk, group=locked_group)
    except Membership.DoesNotExist as exc:
        raise InvalidExpense("Payer must belong to this group.") from exc

    cleaned_title = title.strip()
    if not 1 <= len(cleaned_title) <= 100 or "\x00" in cleaned_title:
        raise InvalidExpense("Enter a title between 1 and 100 characters.")

    if isinstance(total_paise, bool) or not isinstance(total_paise, int) or total_paise <= 0:
        raise InvalidExpense("Total amount must be greater than zero.")

    if not isinstance(deadline, date) or isinstance(deadline, datetime):
        raise InvalidExpense("Enter a valid deadline date.")
    if deadline < group_today(locked_group):
        raise InvalidExpense("Deadline cannot be in the past.")

    ordered_ids: list[int] = []
    seen_ids: set[int] = set()
    for pid in participant_ids:
        if pid not in seen_ids:
            seen_ids.add(pid)
            ordered_ids.append(pid)

    if not ordered_ids:
        raise InvalidExpense("Select at least one person to split this expense with.")
    if locked_payer.pk in seen_ids:
        raise InvalidExpense("Payer cannot owe a share on their own expense.")

    members_by_id = {
        m.pk: m
        for m in Membership.objects.filter(group=locked_group, pk__in=ordered_ids)
    }
    if len(members_by_id) != len(ordered_ids):
        raise InvalidExpense("All participants must belong to this group.")
    ordered_members = [members_by_id[pid] for pid in ordered_ids]

    if split_mode == "equal":
        share_count = len(ordered_members) + (1 if include_payer else 0)
        split_parts = equal_split(total_paise, share_count)
        debtor_parts = split_parts[: len(ordered_members)]
        if any(amount <= 0 for amount in debtor_parts):
            raise InvalidSplit("Total amount is too small to split evenly into positive shares.")
        debtor_amounts = {
            member.pk: amount for member, amount in zip(ordered_members, debtor_parts)
        }
        effective_payer_share = split_parts[-1] if include_payer else 0
    elif split_mode == "custom":
        if custom_amounts is None or set(custom_amounts.keys()) != seen_ids:
            raise InvalidSplit("Enter a custom amount for every selected participant.")
        debtor_amounts = {pid: custom_amounts[pid] for pid in ordered_ids}
        if payer_share_paise is None:
            effective_payer_share = (total_paise - sum(debtor_amounts.values())) if include_payer else 0
        else:
            if not include_payer and payer_share_paise != 0:
                raise InvalidSplit("Your own share must be zero when excluded from the split.")
            effective_payer_share = payer_share_paise
        validate_custom_split(total_paise, effective_payer_share, debtor_amounts)
    else:
        raise InvalidExpense("Choose equal or custom split mode.")

    validated_qr = validate_and_inspect_qr(qr_file) if qr_file is not None else None
    upi_uri = validated_qr.upi_uri if validated_qr else ""
    if not upi_uri and locked_payer.upi_id:
        upi_uri = build_upi_uri(upi_id=locked_payer.upi_id, display_name=locked_payer.display_name)

    expense = Expense(
        group=locked_group,
        payer=locked_payer,
        title=cleaned_title,
        total_paise=total_paise,
        deadline=deadline,
        qr_image=validated_qr.content_file if validated_qr else None,
        qr_sha256=validated_qr.sha256 if validated_qr else "",
        upi_uri=upi_uri,
        status=Expense.Status.OPEN,
    )
    expense.full_clean()
    expense.save()

    for member in ordered_members:
        share = ExpenseShare(
            expense=expense,
            member=member,
            amount_paise=debtor_amounts[member.pk],
            status=ExpenseShare.Status.PENDING,
        )
        share.full_clean()
        share.save()

    ActivityLog.objects.create(
        group=locked_group,
        actor=locked_payer,
        action="expense_created",
        details={
            "expense_id": expense.pk,
            "title": expense.title,
            "total_paise": expense.total_paise,
            "deadline": expense.deadline.isoformat(),
            "split_mode": split_mode,
            "payer_share_paise": effective_payer_share,
            "share_count": len(ordered_members),
        },
    )
    return expense


@transaction.atomic
def cancel_expense(*, expense: Expense, actor: Membership) -> Expense:
    """Cancel an open expense; only the payer can cancel."""
    locked_expense = (
        Expense.objects.select_for_update()
        .select_related("group", "payer")
        .get(pk=expense.pk)
    )
    if actor.group_id != locked_expense.group_id or actor.pk != locked_expense.payer_id:
        raise NotExpensePayer("Only the person who paid can cancel this expense.")
    if locked_expense.status == Expense.Status.CANCELLED:
        return locked_expense
    if locked_expense.status == Expense.Status.SETTLED:
        raise InvalidExpenseState("A settled expense cannot be cancelled.")

    locked_expense.status = Expense.Status.CANCELLED
    locked_expense.full_clean()
    locked_expense.save()

    ActivityLog.objects.create(
        group=locked_expense.group,
        actor=actor,
        action="expense_cancelled",
        details={"expense_id": locked_expense.pk, "title": locked_expense.title},
    )
    return locked_expense


@transaction.atomic
def mark_share_paid(
    *,
    share: ExpenseShare,
    via: str,
    actor: Membership | None = None,
) -> ExpenseShare:
    """Idempotently mark a share paid and settle the expense when no unpaid shares remain."""
    if via not in ExpenseShare.PaidVia.values:
        raise InvalidExpenseState("Unsupported payment verification method.")

    locked_expense = (
        Expense.objects.select_for_update()
        .select_related("group")
        .get(pk=share.expense_id)
    )
    locked_share = (
        ExpenseShare.objects.select_for_update()
        .select_related("member")
        .get(pk=share.pk, expense=locked_expense)
    )

    if actor is not None and actor.group_id != locked_expense.group_id:
        raise NotExpensePayer("Actor must belong to this group.")
    if locked_expense.status == Expense.Status.CANCELLED:
        raise InvalidExpenseState("Cannot mark a share paid on a cancelled expense.")
    if locked_share.status == ExpenseShare.Status.PAID:
        return locked_share
    if locked_share.status == ExpenseShare.Status.WAIVED:
        raise InvalidExpenseState("Revert a waived share to pending before marking it paid.")

    locked_share.status = ExpenseShare.Status.PAID
    locked_share.paid_via = via
    locked_share.paid_at = timezone.now()
    locked_share.full_clean()
    locked_share.save()

    ActivityLog.objects.create(
        group=locked_expense.group,
        actor=actor,
        action="share_paid",
        details={
            "expense_id": locked_expense.pk,
            "share_id": locked_share.pk,
            "member_id": locked_share.member_id,
            "amount_paise": locked_share.amount_paise,
            "via": via,
        },
    )

    has_remaining = (
        locked_expense.shares.filter(
            status__in=[ExpenseShare.Status.PENDING, ExpenseShare.Status.AWAITING_REVIEW]
        )
        .exists()
    )
    if not has_remaining and locked_expense.status != Expense.Status.SETTLED:
        locked_expense.status = Expense.Status.SETTLED
        locked_expense.full_clean()
        locked_expense.save()
        ActivityLog.objects.create(
            group=locked_expense.group,
            actor=actor,
            action="expense_settled",
            details={"expense_id": locked_expense.pk, "title": locked_expense.title},
        )

    return locked_share


@transaction.atomic
def revert_share(*, share: ExpenseShare, actor: Membership) -> ExpenseShare:
    """Idempotently revert a share back to pending; only the payer can revert."""
    locked_expense = (
        Expense.objects.select_for_update()
        .select_related("group")
        .get(pk=share.expense_id)
    )
    if actor.group_id != locked_expense.group_id or actor.pk != locked_expense.payer_id:
        raise NotExpensePayer("Only the person who paid can revert a share.")
    if locked_expense.status == Expense.Status.CANCELLED:
        raise InvalidExpenseState("Cannot revert shares on a cancelled expense.")

    locked_share = (
        ExpenseShare.objects.select_for_update()
        .select_related("member")
        .get(pk=share.pk, expense=locked_expense)
    )
    if locked_share.status == ExpenseShare.Status.PENDING:
        return locked_share

    previous_status = locked_share.status
    locked_share.status = ExpenseShare.Status.PENDING
    locked_share.paid_at = None
    locked_share.paid_via = ""
    locked_share.full_clean()
    locked_share.save()

    if locked_expense.status == Expense.Status.SETTLED:
        locked_expense.status = Expense.Status.OPEN
        locked_expense.full_clean()
        locked_expense.save()

    ActivityLog.objects.create(
        group=locked_expense.group,
        actor=actor,
        action="share_reverted",
        details={
            "expense_id": locked_expense.pk,
            "share_id": locked_share.pk,
            "member_id": locked_share.member_id,
            "previous_status": previous_status,
        },
    )
    return locked_share
