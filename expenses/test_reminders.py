from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone as dt_timezone
from io import BytesIO, StringIO
from threading import Barrier
from zoneinfo import ZoneInfo

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, override_settings
from django.urls import reverse
from PIL import Image

from accounts.models import User
from chat.models import ActivityLog, Group, Message
from chat.selectors import group_messages, messages as conversation_messages
from chat.services import (
    create_group,
    get_or_create_direct_conversation,
    get_or_create_pilot_conversation,
    join_group,
)
from expenses import clock
from expenses.models import Expense, ExpenseShare, ReminderLog
from expenses.reminders import (
    DemoClockError,
    NotDemoOrganiser,
    advance_demo_clock,
    reset_demo_clock,
    send_reminders,
)
from expenses.services import (
    cancel_expense,
    create_expense,
    mark_share_paid,
    submit_payment_proof,
    waive_share,
)

IST = ZoneInfo("Asia/Kolkata")
pytestmark = pytest.mark.django_db


def _qr_file(color=(15, 110, 100), name="qr.png"):
    buf = BytesIO()
    Image.new("RGB", (40, 40), color).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


@pytest.fixture
def reminder_setup(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    riya_u = User.objects.create_user(username="riya", password="pw", first_name="Riya")
    aman_u = User.objects.create_user(username="aman", password="pw", first_name="Aman")
    kabir_u = User.objects.create_user(username="kabir", password="pw", first_name="Kabir")
    outsider_u = User.objects.create_user(username="outsider", password="pw", first_name="Outsider")

    group = create_group(user=riya_u, name="Goa Dinner", display_name="Riya", payment_mode="demo")
    riya = group.memberships.get(user=riya_u)
    aman = join_group(user=aman_u, token=group.invite_token, display_name="Aman")
    kabir = join_group(user=kabir_u, token=group.invite_token, display_name="Kabir")

    return {
        "group": group,
        "riya_u": riya_u,
        "aman_u": aman_u,
        "kabir_u": kabir_u,
        "outsider_u": outsider_u,
        "riya": riya,
        "aman": aman,
        "kabir": kabir,
    }


def _set_wall_time(monkeypatch, ist_dt: datetime) -> None:
    utc_dt = ist_dt.astimezone(dt_timezone.utc)
    monkeypatch.setattr(clock.timezone, "now", lambda: utc_dt)


def test_reminder_timeline_18_00_midnight_and_escalation(reminder_setup, monkeypatch):
    s = reminder_setup
    group = s["group"]

    _set_wall_time(monkeypatch, datetime(2026, 12, 18, 12, 0, tzinfo=IST))
    expense = create_expense(
        group=group,
        payer=s["riya"],
        title="Dinner",
        total_paise=37_500,
        due_at=datetime(2026, 12, 18, 18, 0, tzinfo=IST),
        participant_ids=[s["aman"].pk, s["kabir"].pk],
        split_mode="equal",
        qr_file=_qr_file(),
    )
    aman_share = expense.shares.get(member=s["aman"])
    kabir_share = expense.shares.get(member=s["kabir"])
    dm_ra = get_or_create_direct_conversation(user_a=s["riya_u"], user_b=s["aman_u"])
    dm_rk = get_or_create_direct_conversation(user_a=s["riya_u"], user_b=s["kabir_u"])
    riya_pilot = get_or_create_pilot_conversation(user=s["riya_u"])

    # 17:49 -> too early, nothing sent.
    _set_wall_time(monkeypatch, datetime(2026, 12, 18, 17, 49, tzinfo=IST))
    res = send_reminders()
    assert res.total_sent == 0

    # 17:50 -> one heads-up per pending share (same-day initial request does not block it).
    _set_wall_time(monkeypatch, datetime(2026, 12, 18, 17, 50, tzinfo=IST))
    res = send_reminders()
    assert res.heads_up_sent == 2
    assert res.overdue_sent == 0

    rem_msgs = [m for m in conversation_messages(dm_ra) if m.kind == Message.Kind.REMINDER]
    assert len(rem_msgs) == 1
    assert rem_msgs[0].dedupe_key == f"rem:{aman_share.pk}:heads_up"
    assert "Aman" in rem_msgs[0].text
    assert "Riya" in rem_msgs[0].text
    assert "Dinner" in rem_msgs[0].text
    assert "18:00 IST" in rem_msgs[0].text
    assert rem_msgs[0].attachment

    # Verify Aman sees QR + actions in DM while third member & outsider cannot open reminder/QR, and group chat stays clean.
    client = Client()
    client.force_login(s["aman_u"])
    dm_html = client.get(reverse("chat:chat_detail", args=[dm_ra.pk]), secure=True)
    assert reverse("chat:chat_attachment", args=[dm_ra.pk, rem_msgs[0].pk]) in dm_html.text
    assert "Pay with Razorpay (demo)" in dm_html.text
    assert "I've paid — upload screenshot" in dm_html.text

    client.force_login(s["kabir_u"])
    assert client.get(reverse("chat:chat_detail", args=[dm_ra.pk]), secure=True).status_code == 404
    assert (
        client.get(reverse("chat:chat_attachment", args=[dm_ra.pk, rem_msgs[0].pk]), secure=True).status_code
        == 404
    )
    client.force_login(s["outsider_u"])
    assert client.get(reverse("chat:chat_detail", args=[dm_ra.pk]), secure=True).status_code == 404
    assert group_messages(group) == []

    # 17:59 -> repeat tick sends nothing.
    _set_wall_time(monkeypatch, datetime(2026, 12, 18, 17, 59, tzinfo=IST))
    assert send_reminders().total_sent == 0

    # Kabir submits screenshot awaiting_review just before 18:00 -> excluded from overdue.
    submit_payment_proof(share=kabir_share, actor=s["kabir"], uploaded_file=_qr_file(color=(50, 50, 50)))

    # 18:00 -> overdue for Aman only.
    _set_wall_time(monkeypatch, datetime(2026, 12, 18, 18, 0, tzinfo=IST))
    with override_settings(REMINDER_MAX_OVERDUE_DAYS=2):
        res_due = send_reminders()
        assert res_due.overdue_sent == 1
        assert send_reminders().total_sent == 0  # repeat tick same day sends nothing

        # Cross midnight / next IST date -> overdue #2.
        _set_wall_time(monkeypatch, datetime(2026, 12, 19, 0, 5, tzinfo=IST))
        res_day2 = send_reminders()
        assert res_day2.overdue_sent == 1
        assert send_reminders().total_sent == 0

        # Day after reaching cap -> single escalation to payer's Pilot thread.
        _set_wall_time(monkeypatch, datetime(2026, 12, 20, 9, 0, tzinfo=IST))
        res_esc = send_reminders()
        assert res_esc.overdue_sent == 0
        assert res_esc.escalations_sent == 1
        assert any(m.dedupe_key == f"rem:{aman_share.pk}:escalation" for m in conversation_messages(riya_pilot))

        # Subsequent day -> escalation already sent, nothing repeated.
        _set_wall_time(monkeypatch, datetime(2026, 12, 21, 9, 0, tzinfo=IST))
        assert send_reminders().total_sent == 0

    # Kabir was awaiting_review throughout, so Kabir never got an overdue reminder.
    assert [m for m in conversation_messages(dm_rk) if m.kind == Message.Kind.REMINDER and "overdue" in m.text] == []


def test_missed_heads_up_no_burst_and_ignored_states(reminder_setup, monkeypatch):
    s = reminder_setup
    group = s["group"]

    _set_wall_time(monkeypatch, datetime(2026, 12, 18, 12, 0, tzinfo=IST))
    expense = create_expense(
        group=group,
        payer=s["riya"],
        title="Cab",
        total_paise=30_000,
        due_at=datetime(2026, 12, 18, 18, 0, tzinfo=IST),
        participant_ids=[s["aman"].pk, s["kabir"].pk],
        split_mode="equal",
        qr_file=_qr_file(),
    )
    aman_share = expense.shares.get(member=s["aman"])
    kabir_share = expense.shares.get(member=s["kabir"])

    # Settle Kabir before tick; keep Aman pending; jump 4 days past deadline (missing heads-up & Dec 18..21).
    mark_share_paid(share=kabir_share, via=ExpenseShare.PaidVia.MANUAL, actor=s["riya"])
    _set_wall_time(monkeypatch, datetime(2026, 12, 22, 10, 0, tzinfo=IST))

    res = send_reminders()
    assert res.heads_up_sent == 0
    assert res.overdue_sent == 1
    assert ReminderLog.objects.filter(share=aman_share, kind=ReminderLog.Kind.HEADS_UP).count() == 0
    assert ReminderLog.objects.filter(share=aman_share, kind=ReminderLog.Kind.OVERDUE).count() == 1
    assert ReminderLog.objects.filter(share=kabir_share).count() == 0

    # Waived or cancelled shares also receive nothing on subsequent days.
    waive_share(share=aman_share, actor=s["riya"])
    _set_wall_time(monkeypatch, datetime(2026, 12, 23, 10, 0, tzinfo=IST))
    assert send_reminders().total_sent == 0

    exp2 = create_expense(
        group=group,
        payer=s["riya"],
        title="Cancelled Snacks",
        total_paise=10_000,
        due_at=datetime(2026, 12, 24, 18, 0, tzinfo=IST),
        participant_ids=[s["aman"].pk],
        split_mode="equal",
        qr_file=_qr_file(),
    )
    cancel_expense(expense=exp2, actor=s["riya"])
    _set_wall_time(monkeypatch, datetime(2026, 12, 24, 17, 55, tzinfo=IST))
    assert send_reminders().total_sent == 0


def test_failed_delivery_rolls_back_log_and_retry_succeeds(reminder_setup, monkeypatch):
    s = reminder_setup
    _set_wall_time(monkeypatch, datetime(2026, 12, 18, 12, 0, tzinfo=IST))
    expense = create_expense(
        group=s["group"],
        payer=s["riya"],
        title="Metro",
        total_paise=10_000,
        due_at=datetime(2026, 12, 18, 18, 0, tzinfo=IST),
        participant_ids=[s["aman"].pk],
        split_mode="equal",
        qr_file=_qr_file(),
    )
    aman_share = expense.shares.get(member=s["aman"])

    import expenses.reminders as reminders_mod

    orig_post = reminders_mod.post_pilot_card

    def _boom(**kwargs):
        raise RuntimeError("Simulated write failure")

    monkeypatch.setattr(reminders_mod, "post_pilot_card", _boom)
    _set_wall_time(monkeypatch, datetime(2026, 12, 18, 17, 55, tzinfo=IST))
    with pytest.raises(RuntimeError, match="Simulated write failure"):
        send_reminders()

    # ReminderLog rolled back cleanly with the failed delivery.
    assert ReminderLog.objects.filter(share=aman_share).count() == 0

    # Retry succeeds and commits ReminderLog + Message + ActivityLog together.
    monkeypatch.setattr(reminders_mod, "post_pilot_card", orig_post)
    res = send_reminders()
    assert res.heads_up_sent == 1
    assert ReminderLog.objects.filter(share=aman_share, kind=ReminderLog.Kind.HEADS_UP).count() == 1
    assert ActivityLog.objects.filter(group=s["group"], action="reminder_sent").count() == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_send_reminders_workers_deliver_once(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    riya_u = User.objects.create_user(username="riya_c", password="pw", first_name="Riya")
    aman_u = User.objects.create_user(username="aman_c", password="pw", first_name="Aman")
    group = create_group(user=riya_u, name="Worker Race", display_name="Riya", payment_mode="demo")
    riya = group.memberships.get(user=riya_u)
    aman = join_group(user=aman_u, token=group.invite_token, display_name="Aman")

    # Set simulated time before expense creation so due_at > clock.now(group).
    group.simulated_now = datetime(2026, 12, 18, 17, 0, tzinfo=IST)
    group.simulated_today = date(2026, 12, 18)
    group.save(update_fields=["simulated_now", "simulated_today"])

    expense = create_expense(
        group=group,
        payer=riya,
        title="Coffee",
        total_paise=10_000,
        due_at=datetime(2026, 12, 18, 18, 0, tzinfo=IST),
        participant_ids=[aman.pk],
        split_mode="equal",
        qr_file=_qr_file(),
    )
    share = expense.shares.get(member=aman)

    group.simulated_now = datetime(2026, 12, 18, 17, 55, tzinfo=IST)
    group.save(update_fields=["simulated_now"])

    barrier = Barrier(2)

    def _run():
        connections.close_all()
        try:
            barrier.wait(timeout=5)
            return send_reminders()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run)
        f2 = pool.submit(_run)
        r1 = f1.result()
        r2 = f2.result()

    assert r1.heads_up_sent + r2.heads_up_sent == 1
    assert ReminderLog.objects.filter(share=share, kind=ReminderLog.Kind.HEADS_UP).count() == 1
    dm = get_or_create_direct_conversation(user_a=riya_u, user_b=aman_u)
    assert Message.objects.filter(conversation=dm, kind=Message.Kind.REMINDER).count() == 1


def test_demo_clock_permissions_isolation_replay_and_manual_remind(reminder_setup, monkeypatch):
    s = reminder_setup
    group = s["group"]

    # Create a second demo group on its own independent clock, plus a real group.
    other_group = create_group(user=s["aman_u"], name="Other Demo", display_name="Aman", payment_mode="demo")
    real_group = create_group(user=s["riya_u"], name="Real Group", display_name="Riya", payment_mode="real")

    client = Client()
    # Non-organiser (Aman) gets 403 on Goa Dinner demo clock.
    client.force_login(s["aman_u"])
    assert (
        client.post(
            reverse("expenses:demo_clock", args=[group.pk]),
            {"action": "10m"},
            secure=True,
        ).status_code
        == 403
    )
    aman_dash = client.get(reverse("expenses:dashboard", args=[group.pk]), secure=True)
    assert "Demo time controls" not in aman_dash.text

    # Real group organiser gets 400 on demo clock.
    client.force_login(s["riya_u"])
    assert (
        client.post(
            reverse("expenses:demo_clock", args=[real_group.pk]),
            {"action": "10m"},
            secure=True,
        ).status_code
        == 400
    )

    # Set live baseline to 17:42 IST so +10m reaches 17:52 IST (inside 18:00 heads-up window).
    _set_wall_time(monkeypatch, datetime(2026, 12, 18, 17, 42, tzinfo=IST))
    expense = create_expense(
        group=group,
        payer=s["riya"],
        title="Ferry",
        total_paise=20_000,
        due_at=datetime(2026, 12, 18, 18, 0, tzinfo=IST),
        participant_ids=[s["aman"].pk],
        split_mode="equal",
        qr_file=_qr_file(),
    )
    aman_share = expense.shares.get(member=s["aman"])
    dm_ra = get_or_create_direct_conversation(user_a=s["riya_u"], user_b=s["aman_u"])

    riya_dash = client.get(reverse("expenses:dashboard", args=[group.pk]), secure=True)
    assert "Demo time controls" in riya_dash.text

    resp_10m = client.post(
        reverse("expenses:demo_clock", args=[group.pk]),
        {"action": "10m"},
        follow=True,
        secure=True,
    )
    assert resp_10m.status_code == 200
    assert "Simulated" in resp_10m.text
    group.refresh_from_db()
    other_group.refresh_from_db()
    assert clock.now(group) == datetime(2026, 12, 18, 17, 52, tzinfo=IST)
    # Other group stays on its own live clock untouched.
    assert other_group.simulated_now is None
    assert clock.now(other_group) == datetime(2026, 12, 18, 17, 42, tzinfo=IST)

    # Simulated badge shows on reminder card inside DM.
    dm_page = client.get(reverse("chat:chat_detail", args=[dm_ra.pk]), secure=True)
    assert "Simulated time" in dm_page.text
    assert ReminderLog.objects.filter(share=aman_share, kind=ReminderLog.Kind.HEADS_UP).count() == 1

    # Advance +1 day -> reaches Dec 19 17:52 IST -> overdue sent.
    client.post(reverse("expenses:demo_clock", args=[group.pk]), {"action": "1d"}, secure=True)
    assert ReminderLog.objects.filter(share=aman_share, kind=ReminderLog.Kind.OVERDUE).count() == 1

    # Reset and replay the exact same window -> does NOT resend heads-up or Dec 19 overdue.
    client.post(reverse("expenses:demo_clock", args=[group.pk]), {"action": "reset"}, secure=True)
    group.refresh_from_db()
    assert group.simulated_now is None
    client.post(reverse("expenses:demo_clock", args=[group.pk]), {"action": "10m"}, secure=True)
    assert ReminderLog.objects.filter(share=aman_share, kind=ReminderLog.Kind.HEADS_UP).count() == 1

    # Manual "Remind now": Aman gets 403; Riya succeeds; management command runs cleanly.
    client.force_login(s["aman_u"])
    assert (
        client.post(reverse("expenses:share_remind", args=[group.pk, aman_share.pk]), secure=True).status_code
        == 403
    )
    client.force_login(s["riya_u"])
    remind_resp = client.post(
        reverse("expenses:share_remind", args=[group.pk, aman_share.pk]),
        follow=True,
        secure=True,
    )
    assert remind_resp.status_code == 200
    assert "Reminder sent to Aman" in remind_resp.text

    out = StringIO()
    call_command("send_reminders", "--group", str(group.pk), stdout=out)
    assert "reminders complete:" in out.getvalue()


@pytest.mark.django_db(transaction=True)
def test_migration_0008_preserves_existing_simulated_today():
    connection = connections["default"]
    executor = MigrationExecutor(connection)
    leaf_targets = executor.loader.graph.leaf_nodes()

    executor.migrate([("chat", "0007_cleanup_legacy_fields")])
    old_apps = executor.loader.project_state([("chat", "0007_cleanup_legacy_fields")]).apps
    OldUser = old_apps.get_model("accounts", "User")
    OldGroup = old_apps.get_model("chat", "Group")
    try:
        owner = OldUser.objects.create(username="mig_clock_owner", first_name="Owner")
        grp = OldGroup.objects.create(
            name="Legacy Clock Group",
            payment_mode="demo",
            simulated_today=date(2026, 12, 15),
            created_by=owner,
        )

        executor = MigrationExecutor(connection)
        executor.migrate([("chat", "0008_group_simulated_now_group_valid_group_simulated_now")])
        migrated = Group.objects.get(pk=grp.pk)
        assert migrated.simulated_today == date(2026, 12, 15)
        assert migrated.simulated_now is not None
        assert clock.local_date(migrated.simulated_now) == date(2026, 12, 15)
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(leaf_targets)
