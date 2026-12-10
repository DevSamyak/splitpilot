from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone as dt_timezone
from threading import Barrier

import pytest
from django.db import IntegrityError, connections, transaction

from accounts.models import User
from chat.models import ActivityLog, Membership
from chat.services import create_group, join_group, update_upi_id
from expenses import clock
from expenses.models import Expense, ExpenseShare
from expenses.services import (
    InvalidExpense,
    InvalidExpenseState,
    NotExpensePayer,
    cancel_expense,
    create_expense,
    mark_share_paid,
    revert_share,
)
from expenses.splits import InvalidSplit

pytestmark = pytest.mark.django_db


@pytest.fixture
def members():
    aman_u = User.objects.create_user(username="aman", first_name="Aman")
    kabir_u = User.objects.create_user(username="kabir", first_name="Kabir")
    riya_u = User.objects.create_user(username="riya", first_name="Riya")
    group = create_group(user=aman_u, name="Goa Trip", display_name="Aman", payment_mode="demo")
    aman = group.memberships.get(user=aman_u)
    kabir = join_group(user=kabir_u, token=group.invite_token, display_name="Kabir")
    riya = join_group(user=riya_u, token=group.invite_token, display_name="Riya")
    return group, aman, kabir, riya


def test_group_clock_uses_ist_and_simulated_today(members, monkeypatch):
    group, *_ = members
    # 2026-12-10 19:00 UTC is 2026-12-11 00:30 IST.
    monkeypatch.setattr(
        clock.timezone,
        "now",
        lambda: datetime(2026, 12, 10, 19, 0, tzinfo=dt_timezone.utc),
    )
    assert clock.today(group) == date(2026, 12, 11)

    group.simulated_today = date(2026, 12, 15)
    group.save(update_fields=["simulated_today"])
    assert clock.today(group) == date(2026, 12, 15)


def test_create_expense_500_across_payer_and_two_others(members):
    group, aman, kabir, riya = members
    group.simulated_today = date(2026, 12, 10)
    group.save(update_fields=["simulated_today"])
    update_upi_id(member=aman, upi_id="aman@okicici")

    expense = create_expense(
        group=group,
        payer=aman,
        title="  Dinner  ",
        total_paise=50_000,
        deadline=date(2026, 12, 15),
        participant_ids=[kabir.pk, riya.pk],
        split_mode="equal",
    )

    assert expense.title == "Dinner"
    assert expense.total_paise == 50_000
    assert expense.status == Expense.Status.OPEN
    assert expense.upi_uri == "upi://pay?pa=aman@okicici&pn=Aman"

    shares = list(expense.shares.order_by("pk"))
    assert [(s.member_id, s.amount_paise, s.status) for s in shares] == [
        (kabir.pk, 16_667, ExpenseShare.Status.PENDING),
        (riya.pk, 16_667, ExpenseShare.Status.PENDING),
    ]
    assert not expense.shares.filter(member=aman).exists()

    log = ActivityLog.objects.get(group=group, action="expense_created")
    assert log.actor == aman
    assert log.details["payer_share_paise"] == 16_666
    assert "aman@okicici" not in str(log.details)


def test_create_expense_excludes_payer_when_unchecked_and_custom_splits(members):
    group, aman, kabir, riya = members
    group.simulated_today = date(2026, 12, 10)
    group.save(update_fields=["simulated_today"])

    equal_other_only = create_expense(
        group=group,
        payer=aman,
        title="Cab",
        total_paise=50_000,
        deadline=date(2026, 12, 10),
        participant_ids=[kabir.pk, riya.pk],
        split_mode="equal",
        include_payer=False,
    )
    assert list(equal_other_only.shares.values_list("amount_paise", flat=True)) == [25_000, 25_000]

    custom = create_expense(
        group=group,
        payer=aman,
        title="Groceries",
        total_paise=50_000,
        deadline=date(2026, 12, 12),
        participant_ids=[kabir.pk, riya.pk],
        split_mode="custom",
        payer_share_paise=10_000,
        custom_amounts={kabir.pk: 25_000, riya.pk: 15_000},
    )
    assert list(custom.shares.order_by("pk").values_list("amount_paise", flat=True)) == [25_000, 15_000]


def test_create_expense_rejects_invalid_participants_deadline_or_amounts(members):
    group, aman, kabir, riya = members
    group.simulated_today = date(2026, 12, 10)
    group.save(update_fields=["simulated_today"])

    outsider_u = User.objects.create_user(username="outsider", first_name="Out")
    other_group = create_group(user=outsider_u, name="Other", display_name="Out", payment_mode="real")
    outsider = other_group.memberships.get(user=outsider_u)

    with pytest.raises(InvalidExpense):
        create_expense(
            group=group, payer=aman, title="Bad member", total_paise=10_000,
            deadline=date(2026, 12, 12), participant_ids=[kabir.pk, outsider.pk], split_mode="equal",
        )
    with pytest.raises(InvalidExpense):
        create_expense(
            group=group, payer=outsider, title="Wrong payer", total_paise=10_000,
            deadline=date(2026, 12, 12), participant_ids=[kabir.pk], split_mode="equal",
        )
    with pytest.raises(InvalidExpense):
        create_expense(
            group=group, payer=aman, title="Self owed", total_paise=10_000,
            deadline=date(2026, 12, 12), participant_ids=[aman.pk, kabir.pk], split_mode="equal",
        )
    with pytest.raises(InvalidExpense):
        create_expense(
            group=group, payer=aman, title="Past", total_paise=10_000,
            deadline=date(2026, 12, 9), participant_ids=[kabir.pk], split_mode="equal",
        )
    with pytest.raises(InvalidExpense):
        create_expense(
            group=group, payer=aman, title="Zero", total_paise=0,
            deadline=date(2026, 12, 12), participant_ids=[kabir.pk], split_mode="equal",
        )
    with pytest.raises(InvalidSplit):
        create_expense(
            group=group, payer=aman, title="Mismatch", total_paise=50_000,
            deadline=date(2026, 12, 12), participant_ids=[kabir.pk, riya.pk],
            split_mode="custom", include_payer=False,
            custom_amounts={kabir.pk: 20_000, riya.pk: 20_000},
        )
    assert not Expense.objects.exists()


def test_cancel_mark_paid_and_revert_lifecycle_and_idempotency(members):
    group, aman, kabir, riya = members
    group.simulated_today = date(2026, 12, 10)
    group.save(update_fields=["simulated_today"])

    expense = create_expense(
        group=group, payer=aman, title="Dinner", total_paise=30_000,
        deadline=date(2026, 12, 12), participant_ids=[kabir.pk, riya.pk], split_mode="equal",
    )
    share_k, share_r = list(expense.shares.order_by("pk"))

    with pytest.raises(NotExpensePayer):
        cancel_expense(expense=expense, actor=kabir)

    mark_share_paid(share=share_k, via="manual", actor=aman)
    first_paid_at = ExpenseShare.objects.get(pk=share_k.pk).paid_at
    # Idempotent repeat call.
    mark_share_paid(share=share_k, via="razorpay", actor=aman)
    share_k.refresh_from_db()
    assert share_k.paid_at == first_paid_at
    assert share_k.paid_via == "manual"
    assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 1
    assert Expense.objects.get(pk=expense.pk).status == Expense.Status.OPEN

    # Paying the last remaining share settles the expense automatically.
    mark_share_paid(share=share_r, via="razorpay", actor=None)
    expense.refresh_from_db()
    assert expense.status == Expense.Status.SETTLED
    assert ActivityLog.objects.filter(group=group, action="expense_settled").count() == 1

    # Settled expense cannot be cancelled directly.
    with pytest.raises(InvalidExpenseState):
        cancel_expense(expense=expense, actor=aman)

    # Debtor cannot revert; payer can revert, reopening the expense cleanly and idempotently.
    with pytest.raises(NotExpensePayer):
        revert_share(share=share_r, actor=kabir)
    revert_share(share=share_r, actor=aman)
    revert_share(share=share_r, actor=aman)
    share_r.refresh_from_db()
    expense.refresh_from_db()
    assert share_r.status == ExpenseShare.Status.PENDING
    assert share_r.paid_at is None
    assert share_r.paid_via == ""
    assert expense.status == Expense.Status.OPEN
    assert ActivityLog.objects.filter(group=group, action="share_reverted").count() == 1

    # Cancel open expense idempotently.
    cancel_expense(expense=expense, actor=aman)
    cancel_expense(expense=expense, actor=aman)
    expense.refresh_from_db()
    assert expense.status == Expense.Status.CANCELLED
    assert ActivityLog.objects.filter(group=group, action="expense_cancelled").count() == 1

    with pytest.raises(InvalidExpenseState):
        mark_share_paid(share=share_r, via="manual", actor=aman)


@pytest.mark.django_db(transaction=True)
def test_concurrent_mark_share_paid_logs_once(members):
    group, aman, kabir, riya = members
    expense = create_expense(
        group=group, payer=aman, title="Hostel", total_paise=30_000,
        deadline=clock.today(group), participant_ids=[kabir.pk, riya.pk], split_mode="equal",
    )
    share = expense.shares.get(member=kabir)
    start = Barrier(2)

    def attempt(via):
        try:
            start.wait(timeout=10)
            return mark_share_paid(share=share, via=via, actor=aman).status
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ["manual", "razorpay"]))

    assert results == [ExpenseShare.Status.PAID, ExpenseShare.Status.PAID]
    assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 1


def test_db_constraints_enforce_money_and_unique_links(members):
    group, aman, kabir, riya = members
    expense = create_expense(
        group=group, payer=aman, title="Rent", total_paise=20_000,
        deadline=clock.today(group), participant_ids=[kabir.pk, riya.pk], split_mode="equal",
    )
    # Blank razorpay_link_id is allowed on multiple shares, duplicate non-blank is rejected.
    s1, s2 = list(expense.shares.order_by("pk"))
    assert s1.razorpay_link_id == "" and s2.razorpay_link_id == ""
    s1.razorpay_link_id = "plink_abc"
    s1.save(update_fields=["razorpay_link_id"])
    with pytest.raises(IntegrityError), transaction.atomic():
        ExpenseShare.objects.filter(pk=s2.pk).update(razorpay_link_id="plink_abc")

    with pytest.raises(IntegrityError), transaction.atomic():
        Expense.objects.create(
            group=group, payer=aman, title="Zero", total_paise=0, deadline=clock.today(group),
        )
