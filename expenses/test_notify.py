from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from threading import Barrier
from zoneinfo import ZoneInfo

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connections, transaction
from django.urls import reverse
from PIL import Image
import pytest

from accounts.models import User
from chat.models import ActivityLog, Membership, Message
from chat.services import create_group, join_group
from expenses import clock
from expenses.models import Expense, ExpenseDraft, ExpenseShare
import expenses.notify as notify_mod
from expenses.notify import send_initial_requests
from expenses.services import confirm_expense_draft, create_expense

IST = ZoneInfo("Asia/Kolkata")

pytestmark = pytest.mark.django_db


def _qr_upload(name: str = "qr.png") -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (32, 32), color=(20, 90, 90)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


@pytest.fixture(autouse=True)
def isolated_media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def scenario(monkeypatch):
    monkeypatch.setattr(clock.timezone, "now", lambda: datetime(2026, 12, 10, 12, 0, tzinfo=IST))
    aman_u = User.objects.create_user(username="aman", first_name="Aman")
    kabir_u = User.objects.create_user(username="kabir", first_name="Kabir")
    riya_u = User.objects.create_user(username="riya", first_name="Riya")
    group = create_group(user=aman_u, name="Trip", display_name="Aman", payment_mode="demo")
    aman = group.memberships.get(user=aman_u)
    kabir = join_group(user=kabir_u, token=group.invite_token, display_name="Kabir")
    riya = join_group(user=riya_u, token=group.invite_token, display_name="Riya")
    return group, aman, kabir, riya, aman_u, kabir_u


def test_send_initial_requests_is_idempotent_and_never_posts_to_group_chat(scenario):
    group, aman, kabir, riya, *_ = scenario
    expense = create_expense(
        group=group,
        payer=aman,
        title="Resort",
        total_paise=30_000,
        due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
        participant_ids=[kabir.pk, riya.pk],
        split_mode="equal",
        qr_file=_qr_upload(),
    )

    # create_expense already delivered 2 debtor requests + 1 payer confirmation.
    assert not Message.objects.filter(group=group, recipient__isnull=True).exists()
    assert Message.objects.filter(group=group, recipient=kabir, kind=Message.Kind.PAYMENT_REQUEST).count() == 1
    assert Message.objects.filter(group=group, recipient=riya, kind=Message.Kind.PAYMENT_REQUEST).count() == 1
    assert Message.objects.filter(group=group, recipient=aman, kind=Message.Kind.EXPENSE_CARD).count() == 1
    assert ActivityLog.objects.filter(group=group, action="payment_requests_sent").count() == 1

    # Retrying send_initial_requests directly must create zero duplicate messages or logs.
    assert send_initial_requests(expense) == 0
    assert send_initial_requests(expense) == 0
    assert Message.objects.filter(group=group).count() == 3
    assert ActivityLog.objects.filter(group=group, action="payment_requests_sent").count() == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_confirm_with_same_request_id_creates_one_expense(scenario):
    group, aman, kabir, riya, *_ = scenario
    draft = ExpenseDraft.objects.create(
        group=group,
        payer=aman,
        title="Flight",
        total_paise=30_000,
        due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
        split_mode="equal",
        include_payer=True,
        payer_share_paise=10_000,
        participant_shares=[
            {"member_id": kabir.pk, "amount_paise": 10_000},
            {"member_id": riya.pk, "amount_paise": 10_000},
        ],
        qr_image=_qr_upload(),
        qr_sha256="abc",
    )

    start = Barrier(2)

    def attempt():
        try:
            start.wait(timeout=10)
            return confirm_expense_draft(group=group, payer=aman, request_id=draft.request_id).pk
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        expense_ids = list(pool.map(lambda _: attempt(), range(2)))

    assert len(set(expense_ids)) == 1
    assert Expense.objects.filter(request_id=draft.request_id).count() == 1
    assert ExpenseShare.objects.filter(expense_id=expense_ids[0]).count() == 2
    assert Message.objects.filter(group=group).count() == 3

    # DB unique constraint also prevents duplicate request_id directly.
    with pytest.raises(IntegrityError), transaction.atomic():
        Expense.objects.create(
            group=group,
            payer=aman,
            request_id=draft.request_id,
            title="Dup",
            total_paise=10_000,
            due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
        )


def test_confirm_failure_rolls_back_and_allows_idempotent_retry(client, scenario, monkeypatch):
    group, aman, kabir, riya, aman_u, _ = scenario
    client.force_login(aman_u)

    preview_redirect = client.post(
        reverse("expenses:expense_new", args=[group.pk]),
        {
            "title": "Ferry",
            "total_rupees": "500",
            "due_date": "2026-12-12",
            "due_time": "18:00",
            "participants": [str(kabir.pk), str(riya.pk)],
            "split_mode": "equal",
            "include_payer": "on",
            "qr_file": _qr_upload(),
        },
        secure=True,
    )
    assert preview_redirect.status_code == 302
    draft = ExpenseDraft.objects.get(group=group)

    # Fail inside send_initial_requests on first Confirm attempt (after first debtor message would have written).
    real_post_pilot = notify_mod.post_pilot_message
    call_count = 0

    def flaky_post_pilot(**kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("Simulated delivery error")
        return real_post_pilot(**kwargs)

    monkeypatch.setattr(notify_mod, "post_pilot_message", flaky_post_pilot)

    failed_resp = client.post(
        reverse("expenses:expense_confirm", args=[group.pk]),
        {"request_id": str(draft.request_id)},
        secure=True,
    )
    assert failed_resp.status_code == 200
    assert "please retry" in failed_resp.text.lower()
    assert f'value="{draft.request_id}"' in failed_resp.text
    assert "Retry &amp; send requests" in failed_resp.text

    # Entire transaction rolled back: zero expenses, zero shares, zero Pilot messages, draft stays unconsumed.
    assert not Expense.objects.exists()
    assert not ExpenseShare.objects.exists()
    assert not Message.objects.exists()
    draft.refresh_from_db()
    assert draft.consumed_at is None

    # Restore delivery and retry with the same stable request_id.
    monkeypatch.setattr(notify_mod, "post_pilot_message", real_post_pilot)
    retry_resp = client.post(
        reverse("expenses:expense_confirm", args=[group.pk]),
        {"request_id": str(draft.request_id)},
        secure=True,
    )
    assert retry_resp.status_code == 302
    assert Expense.objects.filter(request_id=draft.request_id).count() == 1
    assert Message.objects.filter(group=group, recipient__isnull=True).count() == 0
    assert Message.objects.filter(group=group, recipient__isnull=False).count() == 3

    # Submitting the same request_id again redirects cleanly without duplicating expense or messages.
    dup_resp = client.post(
        reverse("expenses:expense_confirm", args=[group.pk]),
        {"request_id": str(draft.request_id)},
        secure=True,
    )
    assert dup_resp.status_code == 302
    assert Expense.objects.filter(request_id=draft.request_id).count() == 1
    assert Message.objects.filter(group=group).count() == 3


def test_edit_draft_preserves_values_and_long_member_list_bounds_payer_text(client, scenario):
    group, aman, kabir, riya, aman_u, _ = scenario
    extra_members = []
    for i in range(9):
        long_name = f"VeryLongMemberDisplayName{i:02d}xyz"  # 30 chars (max display_name)
        u = User.objects.create_user(username=f"long{i}", first_name=long_name)
        extra_members.append(join_group(user=u, token=group.invite_token, display_name=long_name))

    # Edit draft without re-uploading QR keeps staged draft QR cleanly.
    client.force_login(aman_u)
    first_post = client.post(
        reverse("expenses:expense_new", args=[group.pk]),
        {
            "title": "Typo Title",
            "total_rupees": "1200",
            "due_date": "2026-12-12",
            "due_time": "18:00",
            "participants": [str(m.pk) for m in [kabir, riya, *extra_members]],
            "split_mode": "equal",
            "include_payer": "on",
            "qr_file": _qr_upload(),
        },
        secure=True,
    )
    first_draft = ExpenseDraft.objects.get()
    assert first_post.status_code == 302

    edit_page = client.get(f"{reverse('expenses:expense_new', args=[group.pk])}?draft={first_draft.request_id}", secure=True)
    assert "Typo Title" in edit_page.text
    assert "Keeping your previewed QR" in edit_page.text

    edited_post = client.post(
        reverse("expenses:expense_new", args=[group.pk]),
        {
            "draft_id": str(first_draft.request_id),
            "title": "Fixed Big Group Dinner Event Across Everyone For Weekend",
            "total_rupees": "1200",
            "due_date": "2026-12-12",
            "due_time": "18:00",
            "participants": [str(m.pk) for m in [kabir, riya, *extra_members]],
            "split_mode": "equal",
            "include_payer": "on",
        },
        secure=True,
    )
    assert edited_post.status_code == 302
    second_draft = ExpenseDraft.objects.exclude(pk=first_draft.pk).get()

    confirm_resp = client.post(
        reverse("expenses:expense_confirm", args=[group.pk]),
        {"request_id": str(second_draft.request_id)},
        secure=True,
    )
    assert confirm_resp.status_code == 302
    payer_msg = Message.objects.get(group=group, recipient=aman, kind=Message.Kind.EXPENSE_CARD)
    assert len(payer_msg.text) <= 500
    assert "11 people" in payer_msg.text
