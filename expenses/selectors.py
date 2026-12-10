from dataclasses import dataclass
import uuid

from django.db.models import Prefetch, QuerySet
from django.shortcuts import get_object_or_404

from chat.models import Group, Membership, Message
from .clock import now as group_now
from .models import Expense, ExpenseDraft, ExpenseShare


@dataclass(frozen=True)
class ShareRowView:
    share: ExpenseShare
    is_overdue: bool
    display_status: str
    display_label: str
    is_mine: bool


@dataclass(frozen=True)
class ExpenseCardView:
    expense: Expense
    share_rows: list[ShareRowView]
    collected_paise: int
    collectable_paise: int
    paid_count: int
    active_count: int
    progress_percent: int
    has_overdue: bool
    is_payer: bool


@dataclass(frozen=True)
class DashboardSummary:
    cards: list[ExpenseCardView]
    open_count: int
    pending_paise: int
    collected_paise: int
    overdue_count: int
    my_pending_paise: int


@dataclass(frozen=True)
class DraftParticipantShareView:
    member: Membership
    amount_paise: int


@dataclass(frozen=True)
class DraftPreviewView:
    draft: ExpenseDraft
    shares: list[DraftParticipantShareView]
    has_qr: bool


@dataclass(frozen=True)
class PilotPaymentRequestCard:
    share: ExpenseShare
    expense: Expense
    is_overdue: bool
    display_status: str
    display_label: str
    has_qr: bool
    can_pay: bool


@dataclass(frozen=True)
class PilotExpenseCard:
    expense: Expense
    share_rows: list[ShareRowView]
    has_qr: bool


def image_field_exists(image_field) -> bool:
    if not image_field or not getattr(image_field, "name", ""):
        return False
    try:
        return bool(image_field.storage.exists(image_field.name))
    except OSError:
        return False


def expenses_for_group(group: Group) -> QuerySet[Expense]:
    return (
        Expense.objects.filter(group=group)
        .select_related("payer")
        .prefetch_related(
            Prefetch(
                "shares",
                queryset=ExpenseShare.objects.select_related("member").order_by("pk"),
            )
        )
        .order_by("-created_at", "-pk")
    )


def get_expense_for_group_or_404(group: Group, expense_id: int) -> Expense:
    return get_object_or_404(
        Expense.objects.select_related("group", "payer"),
        pk=expense_id,
        group=group,
    )


def get_payer_draft_or_404(group: Group, payer: Membership, request_id: uuid.UUID) -> ExpenseDraft:
    return get_object_or_404(
        ExpenseDraft.objects.select_related("group", "payer"),
        group=group,
        payer=payer,
        request_id=request_id,
    )


def build_draft_preview(draft: ExpenseDraft) -> DraftPreviewView:
    ordered_ids = [int(item["member_id"]) for item in draft.participant_shares]
    members_by_id = {
        m.pk: m
        for m in Membership.objects.filter(group_id=draft.group_id, pk__in=ordered_ids)
    }
    share_views = [
        DraftParticipantShareView(
            member=members_by_id[int(item["member_id"])],
            amount_paise=int(item["amount_paise"]),
        )
        for item in draft.participant_shares
        if int(item["member_id"]) in members_by_id
    ]
    return DraftPreviewView(
        draft=draft,
        shares=share_views,
        has_qr=image_field_exists(draft.qr_image),
    )


def _share_status_presentation(share: ExpenseShare, current_now) -> tuple[bool, str, str]:
    overdue = share.is_overdue(current_now)
    if overdue:
        return True, "overdue", "Overdue"
    if share.expense.status == Expense.Status.CANCELLED and share.status != ExpenseShare.Status.PAID:
        return False, "cancelled", "Cancelled"
    return False, share.status, share.get_status_display()


def build_dashboard_summary(group: Group, viewer: Membership) -> DashboardSummary:
    current_now = group_now(group)
    cards: list[ExpenseCardView] = []
    open_count = 0
    total_pending_paise = 0
    total_collected_paise = 0
    overdue_count = 0
    my_pending_paise = 0

    for expense in expenses_for_group(group):
        share_rows: list[ShareRowView] = []
        collected_paise = 0
        collectable_paise = 0
        paid_count = 0
        active_count = 0
        has_overdue = False

        if expense.status == Expense.Status.OPEN:
            open_count += 1

        for share in expense.shares.all():
            overdue = share.is_overdue(current_now)
            if overdue:
                has_overdue = True
                overdue_count += 1
                display_status = "overdue"
                display_label = "Overdue"
            else:
                display_status = share.status
                display_label = share.get_status_display()

            if share.status != ExpenseShare.Status.WAIVED:
                active_count += 1
                collectable_paise += share.amount_paise

            if share.status == ExpenseShare.Status.PAID:
                paid_count += 1
                collected_paise += share.amount_paise
                if expense.status != Expense.Status.CANCELLED:
                    total_collected_paise += share.amount_paise
            elif share.status in {ExpenseShare.Status.PENDING, ExpenseShare.Status.AWAITING_REVIEW}:
                if expense.status == Expense.Status.OPEN:
                    total_pending_paise += share.amount_paise
                    if share.member_id == viewer.pk:
                        my_pending_paise += share.amount_paise

            share_rows.append(
                ShareRowView(
                    share=share,
                    is_overdue=overdue,
                    display_status=display_status,
                    display_label=display_label,
                    is_mine=(share.member_id == viewer.pk),
                )
            )

        progress_percent = round((collected_paise * 100) / collectable_paise) if collectable_paise else 0
        cards.append(
            ExpenseCardView(
                expense=expense,
                share_rows=share_rows,
                collected_paise=collected_paise,
                collectable_paise=collectable_paise,
                paid_count=paid_count,
                active_count=active_count,
                progress_percent=progress_percent,
                has_overdue=has_overdue,
                is_payer=(expense.payer_id == viewer.pk),
            )
        )

    return DashboardSummary(
        cards=cards,
        open_count=open_count,
        pending_paise=total_pending_paise,
        collected_paise=total_collected_paise,
        overdue_count=overdue_count,
        my_pending_paise=my_pending_paise,
    )


def build_pilot_message_context(
    member: Membership,
    messages: list[Message],
) -> dict[str, dict[int, object]]:
    """Resolve live ExpenseShare and Expense views for Pilot inbox cards without trusting payload state."""
    share_ids: list[int] = []
    payer_expense_ids: list[int] = []

    for msg in messages:
        if msg.recipient_id != member.pk:
            continue
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        if msg.kind in {Message.Kind.PAYMENT_REQUEST, Message.Kind.REMINDER}:
            share_id = payload.get("share_id")
            if isinstance(share_id, int):
                share_ids.append(share_id)
        elif msg.kind == Message.Kind.EXPENSE_CARD:
            expense_id = payload.get("expense_id")
            if isinstance(expense_id, int):
                payer_expense_ids.append(expense_id)

    shares_by_id = {
        s.pk: s
        for s in ExpenseShare.objects.filter(
            pk__in=share_ids,
            member=member,
            expense__group_id=member.group_id,
        ).select_related("expense", "expense__payer", "member")
    } if share_ids else {}

    expenses_by_id = {
        e.pk: e
        for e in Expense.objects.filter(
            pk__in=payer_expense_ids,
            payer=member,
            group_id=member.group_id,
        )
        .select_related("payer")
        .prefetch_related(
            Prefetch("shares", queryset=ExpenseShare.objects.select_related("member").order_by("pk"))
        )
    } if payer_expense_ids else {}

    current_now = group_now(member.group)
    payment_cards: dict[int, PilotPaymentRequestCard] = {}
    expense_cards: dict[int, PilotExpenseCard] = {}

    for msg in messages:
        if msg.recipient_id != member.pk:
            continue
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        if msg.kind in {Message.Kind.PAYMENT_REQUEST, Message.Kind.REMINDER}:
            share_id = payload.get("share_id")
            share = shares_by_id.get(share_id) if isinstance(share_id, int) else None
            if share is None:
                continue
            overdue, display_status, display_label = _share_status_presentation(share, current_now)
            can_pay = (
                share.expense.status == Expense.Status.OPEN
                and share.status == ExpenseShare.Status.PENDING
            )
            payment_cards[msg.pk] = PilotPaymentRequestCard(
                share=share,
                expense=share.expense,
                is_overdue=overdue,
                display_status=display_status,
                display_label=display_label,
                has_qr=image_field_exists(share.expense.qr_image),
                can_pay=can_pay,
            )
        elif msg.kind == Message.Kind.EXPENSE_CARD:
            expense_id = payload.get("expense_id")
            expense = expenses_by_id.get(expense_id) if isinstance(expense_id, int) else None
            if expense is None:
                continue
            rows = []
            for share in expense.shares.all():
                overdue, display_status, display_label = _share_status_presentation(share, current_now)
                rows.append(
                    ShareRowView(
                        share=share,
                        is_overdue=overdue,
                        display_status=display_status,
                        display_label=display_label,
                        is_mine=False,
                    )
                )
            expense_cards[msg.pk] = PilotExpenseCard(
                expense=expense,
                share_rows=rows,
                has_qr=image_field_exists(expense.qr_image),
            )

    return {"payment_cards": payment_cards, "expense_cards": expense_cards}


def attach_pilot_cards(member: Membership, messages: list[Message]) -> list[Message]:
    """Attach live DB card view models onto Pilot inbox Message objects for template rendering."""
    cards = build_pilot_message_context(member, messages)
    for msg in messages:
        msg.payment_card = cards["payment_cards"].get(msg.pk)
        msg.expense_card = cards["expense_cards"].get(msg.pk)
    return messages
