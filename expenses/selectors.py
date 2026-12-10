from dataclasses import dataclass

from django.db.models import Prefetch, QuerySet
from django.shortcuts import get_object_or_404

from chat.models import Group, Membership
from .clock import today as group_today
from .models import Expense, ExpenseShare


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


def build_dashboard_summary(group: Group, viewer: Membership) -> DashboardSummary:
    current_date = group_today(group)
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
            overdue = share.is_overdue(current_date)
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
