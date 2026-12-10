from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
import uuid

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from chat.models import ActivityLog, Group, Membership
from .clock import ist_timezone, now as group_now
from .models import Expense, ExpenseDraft, ExpenseShare
from .notify import notify_share_paid, send_initial_requests
from .splits import InvalidSplit, equal_split, validate_custom_split
from .uploads import ValidatedQrUpload, validate_and_inspect_qr


class InvalidExpense(ValueError):
    """Raised when an expense request fails domain validation."""


class NotExpensePayer(ValueError):
    """Raised when a non-payer attempts a payer-only expense action."""


class InvalidExpenseState(ValueError):
    """Raised when an expense or share state transition is not permitted."""


@dataclass(frozen=True)
class _PreparedExpense:
    group: Group
    payer: Membership
    title: str
    total_paise: int
    due_at_ist: datetime
    ordered_members: list[Membership]
    debtor_amounts: dict[int, int]
    effective_payer_share: int
    split_mode: str
    include_payer: bool
    validated_qr: ValidatedQrUpload | None
    upi_uri: str


def build_upi_uri(*, upi_id: str, display_name: str) -> str:
    cleaned = upi_id.strip()
    if not cleaned:
        return ""
    pa = quote(cleaned, safe="@._-")
    pn = quote(display_name.strip() or "Member", safe="")
    return f"upi://pay?pa={pa}&pn={pn}"[:500]


def _prepare_expense_data(
    *,
    locked_group: Group,
    locked_payer: Membership,
    title: str,
    total_paise: int,
    due_at: datetime,
    participant_ids: Iterable[int],
    split_mode: str,
    include_payer: bool,
    payer_share_paise: int | None,
    custom_amounts: Mapping[int, int] | None,
    qr_file,
    require_qr: bool,
) -> _PreparedExpense:
    cleaned_title = title.strip()
    if not 1 <= len(cleaned_title) <= 100 or "\x00" in cleaned_title:
        raise InvalidExpense("Enter a title between 1 and 100 characters.")

    if isinstance(total_paise, bool) or not isinstance(total_paise, int) or total_paise <= 0:
        raise InvalidExpense("Total amount must be greater than zero.")

    if not isinstance(due_at, datetime) or timezone.is_naive(due_at):
        raise InvalidExpense("Enter a valid deadline date and time in IST.")
    due_at_ist = timezone.localtime(due_at, ist_timezone())
    if due_at_ist <= group_now(locked_group):
        raise InvalidExpense("Deadline must be in the future.")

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

    if require_qr and qr_file is None:
        raise InvalidExpense("Upload your UPI QR image (PNG, JPEG, or WebP).")

    validated_qr = validate_and_inspect_qr(qr_file) if qr_file is not None else None
    upi_uri = validated_qr.upi_uri if validated_qr else ""
    if not upi_uri and locked_payer.upi_id:
        upi_uri = build_upi_uri(upi_id=locked_payer.upi_id, display_name=locked_payer.display_name)

    return _PreparedExpense(
        group=locked_group,
        payer=locked_payer,
        title=cleaned_title,
        total_paise=total_paise,
        due_at_ist=due_at_ist,
        ordered_members=ordered_members,
        debtor_amounts=debtor_amounts,
        effective_payer_share=effective_payer_share,
        split_mode=split_mode,
        include_payer=include_payer,
        validated_qr=validated_qr,
        upi_uri=upi_uri,
    )


def _content_file_from_field(image_field, fallback_name: str = "qr.png") -> ContentFile:
    try:
        with image_field.open("rb") as fh:
            data = fh.read()
    except (FileNotFoundError, OSError, ValueError) as exc:
        raise InvalidExpense("Your preview QR is no longer available. Please upload your QR again.") from exc
    return ContentFile(data, name=Path(image_field.name or fallback_name).name)


@transaction.atomic
def create_expense_draft(
    *,
    group: Group,
    payer: Membership,
    title: str,
    total_paise: int,
    due_at: datetime,
    participant_ids: Iterable[int],
    split_mode: str,
    include_payer: bool = True,
    payer_share_paise: int | None = None,
    custom_amounts: Mapping[int, int] | None = None,
    qr_file=None,
    source_draft: ExpenseDraft | None = None,
) -> ExpenseDraft:
    """Validate and stage an expense request preview without sending any Pilot requests."""
    locked_group = Group.objects.select_for_update().get(pk=group.pk)
    try:
        locked_payer = Membership.objects.select_for_update().get(pk=payer.pk, group=locked_group)
    except Membership.DoesNotExist as exc:
        raise InvalidExpense("Payer must belong to this group.") from exc

    effective_qr_file = qr_file
    if effective_qr_file is None and source_draft is not None:
        if (
            source_draft.group_id != locked_group.pk
            or source_draft.payer_id != locked_payer.pk
            or source_draft.consumed_at is not None
        ):
            raise InvalidExpense("Upload your UPI QR image (PNG, JPEG, or WebP).")
        effective_qr_file = _content_file_from_field(source_draft.qr_image)

    prepared = _prepare_expense_data(
        locked_group=locked_group,
        locked_payer=locked_payer,
        title=title,
        total_paise=total_paise,
        due_at=due_at,
        participant_ids=participant_ids,
        split_mode=split_mode,
        include_payer=include_payer,
        payer_share_paise=payer_share_paise,
        custom_amounts=custom_amounts,
        qr_file=effective_qr_file,
        require_qr=True,
    )

    draft = ExpenseDraft(
        group=prepared.group,
        payer=prepared.payer,
        title=prepared.title,
        total_paise=prepared.total_paise,
        due_at=prepared.due_at_ist,
        split_mode=prepared.split_mode,
        include_payer=prepared.include_payer,
        payer_share_paise=prepared.effective_payer_share,
        participant_shares=[
            {"member_id": member.pk, "amount_paise": prepared.debtor_amounts[member.pk]}
            for member in prepared.ordered_members
        ],
        qr_image=prepared.validated_qr.content_file,
        qr_sha256=prepared.validated_qr.sha256,
        upi_uri=prepared.upi_uri,
    )
    draft.full_clean()
    draft.save()
    return draft


@transaction.atomic
def confirm_expense_draft(
    *,
    group: Group,
    payer: Membership,
    request_id: uuid.UUID,
) -> Expense:
    """Confirm a staged draft idempotently using its stable request_id."""
    locked_group = Group.objects.select_for_update().get(pk=group.pk)
    try:
        locked_payer = Membership.objects.select_for_update().get(pk=payer.pk, group=locked_group)
    except Membership.DoesNotExist as exc:
        raise InvalidExpense("Payer must belong to this group.") from exc

    existing = Expense.objects.select_for_update().filter(request_id=request_id).first()
    if existing is not None:
        if existing.group_id != locked_group.pk or existing.payer_id != locked_payer.pk:
            raise InvalidExpense("Invalid expense confirmation request.")
        send_initial_requests(existing)
        return existing

    draft = ExpenseDraft.objects.select_for_update().get(
        request_id=request_id,
        group=locked_group,
        payer=locked_payer,
    )
    qr_file = _content_file_from_field(draft.qr_image)
    participant_ids = [int(item["member_id"]) for item in draft.participant_shares]
    custom_amounts = (
        {int(item["member_id"]): int(item["amount_paise"]) for item in draft.participant_shares}
        if draft.split_mode == "custom"
        else None
    )
    expense = create_expense(
        group=locked_group,
        payer=locked_payer,
        title=draft.title,
        total_paise=draft.total_paise,
        due_at=draft.due_at,
        participant_ids=participant_ids,
        split_mode=draft.split_mode,
        include_payer=draft.include_payer,
        payer_share_paise=draft.payer_share_paise if draft.split_mode == "custom" else None,
        custom_amounts=custom_amounts,
        qr_file=qr_file,
        request_id=draft.request_id,
        require_qr=True,
    )
    draft.consumed_at = timezone.now()
    draft.save(update_fields=["consumed_at"])
    return expense


@transaction.atomic
def create_expense(
    *,
    group: Group,
    payer: Membership,
    title: str,
    total_paise: int,
    due_at: datetime,
    participant_ids: Iterable[int],
    split_mode: str,
    include_payer: bool = True,
    payer_share_paise: int | None = None,
    custom_amounts: Mapping[int, int] | None = None,
    qr_file=None,
    request_id: uuid.UUID | None = None,
    require_qr: bool = False,
) -> Expense:
    """Create an expense, shares, and initial Pilot requests atomically and idempotently."""
    locked_group = Group.objects.select_for_update().get(pk=group.pk)

    try:
        locked_payer = Membership.objects.select_for_update().get(pk=payer.pk, group=locked_group)
    except Membership.DoesNotExist as exc:
        raise InvalidExpense("Payer must belong to this group.") from exc

    if request_id is not None:
        existing = Expense.objects.select_for_update().filter(request_id=request_id).first()
        if existing is not None:
            if existing.group_id != locked_group.pk or existing.payer_id != locked_payer.pk:
                raise InvalidExpense("Invalid expense confirmation request.")
            send_initial_requests(existing)
            return existing

    prepared = _prepare_expense_data(
        locked_group=locked_group,
        locked_payer=locked_payer,
        title=title,
        total_paise=total_paise,
        due_at=due_at,
        participant_ids=participant_ids,
        split_mode=split_mode,
        include_payer=include_payer,
        payer_share_paise=payer_share_paise,
        custom_amounts=custom_amounts,
        qr_file=qr_file,
        require_qr=require_qr,
    )

    expense = Expense(
        group=prepared.group,
        payer=prepared.payer,
        request_id=request_id,
        title=prepared.title,
        total_paise=prepared.total_paise,
        due_at=prepared.due_at_ist,
        qr_image=prepared.validated_qr.content_file if prepared.validated_qr else None,
        qr_sha256=prepared.validated_qr.sha256 if prepared.validated_qr else "",
        upi_uri=prepared.upi_uri,
        status=Expense.Status.OPEN,
    )
    expense.full_clean()
    expense.save()

    for member in prepared.ordered_members:
        share = ExpenseShare(
            expense=expense,
            member=member,
            amount_paise=prepared.debtor_amounts[member.pk],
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
            "due_at": prepared.due_at_ist.isoformat(),
            "split_mode": split_mode,
            "payer_share_paise": prepared.effective_payer_share,
            "share_count": len(prepared.ordered_members),
        },
    )
    send_initial_requests(expense)
    return expense


@transaction.atomic
def cancel_expense(*, expense: Expense, actor: Membership, payment_provider=None) -> Expense:
    """Cancel an open expense and any active unpaid payment links; only the payer can cancel."""
    group_id = Expense.objects.values_list("group_id", flat=True).get(pk=expense.pk)
    Group.objects.select_for_update().only("pk").get(pk=group_id)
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

    locked_shares = list(locked_expense.shares.select_for_update().order_by("pk"))
    shares_with_links = [
        share
        for share in locked_shares
        if share.status != ExpenseShare.Status.PAID and share.razorpay_link_id
    ]
    if shares_with_links:
        from payments.services import cancel_share_payment_link

        for share in shares_with_links:
            cancel_share_payment_link(
                share=share,
                provider=payment_provider,
                ignore_provider_error=True,
            )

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
    payment_provider=None,
) -> ExpenseShare:
    """Idempotently mark a share paid and settle the expense when no unpaid shares remain."""
    if via not in ExpenseShare.PaidVia.values:
        raise InvalidExpenseState("Unsupported payment verification method.")

    group_id = Expense.objects.values_list("group_id", flat=True).get(pk=share.expense_id)
    Group.objects.select_for_update().only("pk").get(pk=group_id)
    locked_expense = (
        Expense.objects.select_for_update()
        .select_related("group", "payer")
        .get(pk=share.expense_id)
    )
    locked_share = (
        ExpenseShare.objects.select_for_update()
        .select_related("member", "expense", "expense__group", "expense__payer")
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

    if via != ExpenseShare.PaidVia.RAZORPAY and locked_share.razorpay_link_id:
        from payments.services import cancel_share_payment_link

        cancel_share_payment_link(
            share=locked_share,
            provider=payment_provider,
            ignore_provider_error=True,
        )
        locked_share.refresh_from_db(fields=["razorpay_link_id", "razorpay_link_url"])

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

    if via in {ExpenseShare.PaidVia.RAZORPAY, ExpenseShare.PaidVia.SCREENSHOT}:
        locked_share.expense = locked_expense
        notify_share_paid(share=locked_share)

    return locked_share


@transaction.atomic
def waive_share(
    *,
    share: ExpenseShare,
    actor: Membership,
    payment_provider=None,
) -> ExpenseShare:
    """Idempotently waive an unpaid share and settle the expense if no unpaid shares remain."""
    group_id = Expense.objects.values_list("group_id", flat=True).get(pk=share.expense_id)
    Group.objects.select_for_update().only("pk").get(pk=group_id)
    locked_expense = (
        Expense.objects.select_for_update()
        .select_related("group", "payer")
        .get(pk=share.expense_id)
    )
    if actor.group_id != locked_expense.group_id or actor.pk != locked_expense.payer_id:
        raise NotExpensePayer("Only the person who paid can waive a share.")
    if locked_expense.status == Expense.Status.CANCELLED:
        raise InvalidExpenseState("Cannot waive a share on a cancelled expense.")

    locked_share = (
        ExpenseShare.objects.select_for_update()
        .select_related("member")
        .get(pk=share.pk, expense=locked_expense)
    )
    if locked_share.status == ExpenseShare.Status.WAIVED:
        return locked_share
    if locked_share.status == ExpenseShare.Status.PAID:
        raise InvalidExpenseState("Cannot waive a share that has already been paid.")

    if locked_share.razorpay_link_id:
        from payments.services import cancel_share_payment_link

        cancel_share_payment_link(
            share=locked_share,
            provider=payment_provider,
            ignore_provider_error=True,
        )
        locked_share.refresh_from_db(fields=["razorpay_link_id", "razorpay_link_url"])

    locked_share.status = ExpenseShare.Status.WAIVED
    locked_share.paid_at = None
    locked_share.paid_via = ""
    locked_share.full_clean()
    locked_share.save()

    ActivityLog.objects.create(
        group=locked_expense.group,
        actor=actor,
        action="share_waived",
        details={
            "expense_id": locked_expense.pk,
            "share_id": locked_share.pk,
            "member_id": locked_share.member_id,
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
def revert_share(*, share: ExpenseShare, actor: Membership, payment_provider=None) -> ExpenseShare:
    """Idempotently revert a share back to pending; only the payer can revert."""
    group_id = Expense.objects.values_list("group_id", flat=True).get(pk=share.expense_id)
    Group.objects.select_for_update().only("pk").get(pk=group_id)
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
    if locked_share.razorpay_link_id:
        if previous_status != ExpenseShare.Status.PAID:
            from payments.services import cancel_share_payment_link

            cancel_share_payment_link(
                share=locked_share,
                provider=payment_provider,
                ignore_provider_error=True,
            )
            locked_share.refresh_from_db(fields=["razorpay_link_id", "razorpay_link_url"])
        else:
            locked_share.razorpay_link_id = ""
            locked_share.razorpay_link_url = ""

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
