from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timezone as dt_timezone
from threading import Barrier
from zoneinfo import ZoneInfo

import pytest
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor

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

IST = ZoneInfo("Asia/Kolkata")

pytestmark = pytest.mark.django_db


def ist_dt(year: int, month: int, day: int, hour: int = 18, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=IST)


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


def test_group_clock_uses_ist_wall_time_and_demo_only_simulation(members, monkeypatch):
    group, aman, *_ = members
    # 2026-12-10 19:00 UTC is 2026-12-11 00:30 IST.
    monkeypatch.setattr(
        clock.timezone,
        "now",
        lambda: datetime(2026, 12, 10, 19, 0, tzinfo=dt_timezone.utc),
    )
    assert clock.now(group) == ist_dt(2026, 12, 11, 0, 30)
    assert clock.today(group) == date(2026, 12, 11)

    group.simulated_today = date(2026, 12, 15)
    group.save(update_fields=["simulated_today"])
    assert clock.now(group) == ist_dt(2026, 12, 15, 0, 30)
    assert clock.today(group) == date(2026, 12, 15)

    real_group = create_group(user=aman.user, name="Real Group", display_name="Aman", payment_mode="real")
    real_group.simulated_today = date(2026, 12, 20)
    assert clock.now(real_group) == ist_dt(2026, 12, 11, 0, 30)
    assert clock.today(real_group) == date(2026, 12, 11)


def test_create_expense_500_across_payer_and_two_others(members, monkeypatch):
    group, aman, kabir, riya = members
    monkeypatch.setattr(clock.timezone, "now", lambda: ist_dt(2026, 12, 10, 12, 0))
    update_upi_id(member=aman, upi_id="aman@okicici")

    expense = create_expense(
        group=group,
        payer=aman,
        title="  Dinner  ",
        total_paise=50_000,
        due_at=ist_dt(2026, 12, 15, 18, 0),
        participant_ids=[kabir.pk, riya.pk],
        split_mode="equal",
    )

    assert expense.title == "Dinner"
    assert expense.total_paise == 50_000
    assert expense.due_at == ist_dt(2026, 12, 15, 18, 0)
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
    assert log.details["due_at"] == "2026-12-15T18:00:00+05:30"
    assert "aman@okicici" not in str(log.details)


def test_create_expense_allows_deadline_later_today_and_tracks_midnight_rollover(members, monkeypatch):
    group, aman, kabir, riya = members
    monkeypatch.setattr(clock.timezone, "now", lambda: ist_dt(2026, 12, 10, 14, 0))

    same_day_expense = create_expense(
        group=group,
        payer=aman,
        title="Cab",
        total_paise=50_000,
        due_at=ist_dt(2026, 12, 10, 18, 0),
        participant_ids=[kabir.pk, riya.pk],
        split_mode="equal",
        include_payer=False,
    )
    assert list(same_day_expense.shares.values_list("amount_paise", flat=True)) == [25_000, 25_000]
    share_k = same_day_expense.shares.get(member=kabir)
    assert not share_k.is_overdue(ist_dt(2026, 12, 10, 17, 59))
    assert share_k.is_overdue(ist_dt(2026, 12, 10, 18, 0))

    late_night = create_expense(
        group=group,
        payer=aman,
        title="Late Snacks",
        total_paise=20_000,
        due_at=ist_dt(2026, 12, 10, 23, 59),
        participant_ids=[kabir.pk],
        split_mode="equal",
    )
    late_share = late_night.shares.get()
    # 2026-12-10 18:28 UTC = 23:58 IST (still before 23:59 IST)
    monkeypatch.setattr(clock.timezone, "now", lambda: datetime(2026, 12, 10, 18, 28, tzinfo=dt_timezone.utc))
    assert not late_share.is_overdue(clock.now(group))
    # 2026-12-10 18:30 UTC = 2026-12-11 00:00 IST (midnight rollover)
    monkeypatch.setattr(clock.timezone, "now", lambda: datetime(2026, 12, 10, 18, 30, tzinfo=dt_timezone.utc))
    assert clock.today(group) == date(2026, 12, 11)
    assert late_share.is_overdue(clock.now(group))

    custom = create_expense(
        group=group,
        payer=aman,
        title="Groceries",
        total_paise=50_000,
        due_at=ist_dt(2026, 12, 12, 18, 0),
        participant_ids=[kabir.pk, riya.pk],
        split_mode="custom",
        payer_share_paise=10_000,
        custom_amounts={kabir.pk: 25_000, riya.pk: 15_000},
    )
    assert list(custom.shares.order_by("pk").values_list("amount_paise", flat=True)) == [25_000, 15_000]


def test_create_expense_rejects_invalid_participants_deadline_or_amounts(members, monkeypatch):
    group, aman, kabir, riya = members
    monkeypatch.setattr(clock.timezone, "now", lambda: ist_dt(2026, 12, 10, 14, 0))

    outsider_u = User.objects.create_user(username="outsider", first_name="Out")
    other_group = create_group(user=outsider_u, name="Other", display_name="Out", payment_mode="real")
    outsider = other_group.memberships.get(user=outsider_u)

    with pytest.raises(InvalidExpense):
        create_expense(
            group=group, payer=aman, title="Bad member", total_paise=10_000,
            due_at=ist_dt(2026, 12, 12, 18, 0), participant_ids=[kabir.pk, outsider.pk], split_mode="equal",
        )
    with pytest.raises(InvalidExpense):
        create_expense(
            group=group, payer=outsider, title="Wrong payer", total_paise=10_000,
            due_at=ist_dt(2026, 12, 12, 18, 0), participant_ids=[kabir.pk], split_mode="equal",
        )
    with pytest.raises(InvalidExpense):
        create_expense(
            group=group, payer=aman, title="Self owed", total_paise=10_000,
            due_at=ist_dt(2026, 12, 12, 18, 0), participant_ids=[aman.pk, kabir.pk], split_mode="equal",
        )
    with pytest.raises(InvalidExpense):
        create_expense(
            group=group, payer=aman, title="Past instant", total_paise=10_000,
            due_at=ist_dt(2026, 12, 10, 13, 59), participant_ids=[kabir.pk], split_mode="equal",
        )
    with pytest.raises(InvalidExpense):
        create_expense(
            group=group, payer=aman, title="Naive instant", total_paise=10_000,
            due_at=datetime(2026, 12, 12, 18, 0), participant_ids=[kabir.pk], split_mode="equal",
        )
    with pytest.raises(InvalidExpense):
        create_expense(
            group=group, payer=aman, title="Zero", total_paise=0,
            due_at=ist_dt(2026, 12, 12, 18, 0), participant_ids=[kabir.pk], split_mode="equal",
        )
    with pytest.raises(InvalidSplit):
        create_expense(
            group=group, payer=aman, title="Mismatch", total_paise=50_000,
            due_at=ist_dt(2026, 12, 12, 18, 0), participant_ids=[kabir.pk, riya.pk],
            split_mode="custom", include_payer=False,
            custom_amounts={kabir.pk: 20_000, riya.pk: 20_000},
        )
    assert not Expense.objects.exists()


def test_cancel_mark_paid_and_revert_lifecycle_and_idempotency(members, monkeypatch):
    group, aman, kabir, riya = members
    monkeypatch.setattr(clock.timezone, "now", lambda: ist_dt(2026, 12, 10, 12, 0))

    expense = create_expense(
        group=group, payer=aman, title="Dinner", total_paise=30_000,
        due_at=ist_dt(2026, 12, 12, 18, 0), participant_ids=[kabir.pk, riya.pk], split_mode="equal",
    )
    share_k, share_r = list(expense.shares.order_by("pk"))

    with pytest.raises(NotExpensePayer):
        cancel_expense(expense=expense, actor=kabir)

    mark_share_paid(share=share_k, via="manual", actor=aman)
    first_paid_at = ExpenseShare.objects.get(pk=share_k.pk).paid_at
    mark_share_paid(share=share_k, via="razorpay", actor=aman)
    share_k.refresh_from_db()
    assert share_k.paid_at == first_paid_at
    assert share_k.paid_via == "manual"
    assert ActivityLog.objects.filter(group=group, action="share_paid").count() == 1
    assert Expense.objects.get(pk=expense.pk).status == Expense.Status.OPEN

    mark_share_paid(share=share_r, via="razorpay", actor=None)
    expense.refresh_from_db()
    assert expense.status == Expense.Status.SETTLED
    assert ActivityLog.objects.filter(group=group, action="expense_settled").count() == 1

    with pytest.raises(InvalidExpenseState):
        cancel_expense(expense=expense, actor=aman)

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

    cancel_expense(expense=expense, actor=aman)
    cancel_expense(expense=expense, actor=aman)
    expense.refresh_from_db()
    assert expense.status == Expense.Status.CANCELLED
    assert ActivityLog.objects.filter(group=group, action="expense_cancelled").count() == 1

    with pytest.raises(InvalidExpenseState):
        mark_share_paid(share=share_r, via="manual", actor=aman)


@pytest.mark.django_db(transaction=True)
def test_concurrent_mark_share_paid_logs_once(members, monkeypatch):
    group, aman, kabir, riya = members
    monkeypatch.setattr(clock.timezone, "now", lambda: ist_dt(2026, 12, 10, 12, 0))
    expense = create_expense(
        group=group, payer=aman, title="Hostel", total_paise=30_000,
        due_at=ist_dt(2026, 12, 10, 23, 59), participant_ids=[kabir.pk, riya.pk], split_mode="equal",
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


def test_db_constraints_enforce_money_and_unique_links(members, monkeypatch):
    group, aman, kabir, riya = members
    monkeypatch.setattr(clock.timezone, "now", lambda: ist_dt(2026, 12, 10, 12, 0))
    expense = create_expense(
        group=group, payer=aman, title="Rent", total_paise=20_000,
        due_at=ist_dt(2026, 12, 10, 23, 59), participant_ids=[kabir.pk, riya.pk], split_mode="equal",
    )
    s1, s2 = list(expense.shares.order_by("pk"))
    assert s1.razorpay_link_id == "" and s2.razorpay_link_id == ""
    s1.razorpay_link_id = "plink_abc"
    s1.save(update_fields=["razorpay_link_id"])
    with pytest.raises(IntegrityError), transaction.atomic():
        ExpenseShare.objects.filter(pk=s2.pk).update(razorpay_link_id="plink_abc")

    with pytest.raises(IntegrityError), transaction.atomic():
        Expense.objects.create(
            group=group, payer=aman, title="Zero", total_paise=0, due_at=ist_dt(2026, 12, 10, 23, 59),
        )


@pytest.mark.django_db(transaction=True)
def test_due_at_migration_backfills_existing_row_preserving_ids_and_shares():
    executor = MigrationExecutor(connection)
    migrate_from = [("chat", "0003_pilot_inbox"), ("expenses", "0001_initial")]
    migrate_step4 = [("chat", "0003_pilot_inbox"), ("expenses", "0004_require_due_at_remove_deadline")]
    migrate_latest = [("chat", "0003_pilot_inbox"), ("expenses", "0005_preview_and_notify_tracking")]

    executor.migrate(migrate_from)
    try:
        old_apps = executor.loader.project_state(migrate_from).apps
        UserModel = old_apps.get_model("accounts", "User")
        GroupModel = old_apps.get_model("chat", "Group")
        MembershipModel = old_apps.get_model("chat", "Membership")
        OldExpense = old_apps.get_model("expenses", "Expense")
        OldShare = old_apps.get_model("expenses", "ExpenseShare")

        aman_u = UserModel.objects.create(username="mig_aman", first_name="Aman")
        kabir_u = UserModel.objects.create(username="mig_kabir", first_name="Kabir")
        group = GroupModel.objects.create(name="Legacy", created_by=aman_u, payment_mode="demo")
        aman = MembershipModel.objects.create(group=group, user=aman_u, display_name="Aman")
        kabir = MembershipModel.objects.create(group=group, user=kabir_u, display_name="Kabir")
        old_exp = OldExpense.objects.create(
            group=group,
            payer=aman,
            title="Legacy Dinner",
            total_paise=30_000,
            deadline=date(2026, 12, 15),
        )
        old_share = OldShare.objects.create(
            expense=old_exp,
            member=kabir,
            amount_paise=15_000,
            status="pending",
        )
        saved_expense_id = old_exp.pk
        saved_share_id = old_share.pk

        executor.loader.build_graph()
        executor.migrate(migrate_step4)
        new_apps = executor.loader.project_state(migrate_step4).apps
        NewExpense = new_apps.get_model("expenses", "Expense")
        NewShare = new_apps.get_model("expenses", "ExpenseShare")

        migrated_exp = NewExpense.objects.get(pk=saved_expense_id)
        assert migrated_exp.due_at == datetime.combine(date(2026, 12, 15), time(23, 59), tzinfo=IST)
        migrated_share = NewShare.objects.get(pk=saved_share_id)
        assert (migrated_share.expense_id, migrated_share.amount_paise, migrated_share.status) == (
            saved_expense_id,
            15_000,
            "pending",
        )
    finally:
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
