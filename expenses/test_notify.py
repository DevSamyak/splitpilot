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
from chat.models import ActivityLog, Conversation, Message
from chat.selectors import unread_count
from chat.services import (
    create_group,
    get_or_create_direct_conversation,
    get_or_create_pilot_conversation,
    join_group,
)
from expenses import clock
from expenses.models import Expense, ExpenseDraft, ExpenseShare
import expenses.notify as notify_mod
from expenses.notify import notify_share_paid, send_initial_requests
from expenses.services import confirm_expense_draft, create_expense, mark_share_paid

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
    return group, aman, kabir, riya, aman_u, kabir_u, riya_u


def test_send_initial_requests_posts_to_direct_chats_and_pilot_thread_idempotently(scenario):
    group, aman, kabir, riya, aman_u, kabir_u, riya_u = scenario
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
    share_k, share_r = list(expense.shares.order_by("pk"))

    group_conv = Conversation.objects.get(kind=Conversation.Kind.GROUP, group=group)
    dm_ak = get_or_create_direct_conversation(user_a=aman_u, user_b=kabir_u)
    dm_ar = get_or_create_direct_conversation(user_a=aman_u, user_b=riya_u)
    aman_pilot = get_or_create_pilot_conversation(user=aman_u)

    # Zero messages in group conversation.
    assert Message.objects.filter(conversation=group_conv).count() == 0

    # One payment_request with QR attachment and req:<share_id> dedupe key in each direct chat.
    req_k = Message.objects.get(conversation=dm_ak, kind=Message.Kind.PAYMENT_REQUEST)
    req_r = Message.objects.get(conversation=dm_ar, kind=Message.Kind.PAYMENT_REQUEST)
    assert req_k.dedupe_key == f"req:{share_k.pk}"
    assert req_r.dedupe_key == f"req:{share_r.pk}"
    assert req_k.sender_id is None
    assert req_r.sender_id is None
    assert bool(req_k.attachment)
    assert bool(req_r.attachment)

    # Payer's Pilot thread records the request summary.
    pilot_summary = Message.objects.get(conversation=aman_pilot, dedupe_key=f"exp:{expense.pk}:requested")
    assert "You requested ₹200 from Kabir and Riya for Resort (Trip)." == pilot_summary.text
    assert ActivityLog.objects.filter(group=group, action="payment_requests_sent").count() == 1

    # Retrying send_initial_requests creates zero duplicate messages or logs.
    assert send_initial_requests(expense) == 0
    assert send_initial_requests(expense) == 0
    assert Message.objects.filter(conversation=dm_ak).count() == 1
    assert Message.objects.filter(conversation=dm_ar).count() == 1
    assert Message.objects.filter(conversation=aman_pilot).count() == 1
    assert ActivityLog.objects.filter(group=group, action="payment_requests_sent").count() == 1


def test_notify_share_paid_posts_dm_receipt_pilot_history_and_settled_notice(scenario):
    group, aman, kabir, riya, aman_u, kabir_u, riya_u = scenario
    expense = create_expense(
        group=group,
        payer=aman,
        title="Dinner",
        total_paise=50_000,
        due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
        participant_ids=[kabir.pk, riya.pk],
        split_mode="equal",
        qr_file=_qr_upload(),
    )
    share_k, share_r = list(expense.shares.order_by("pk"))

    dm_ak = get_or_create_direct_conversation(user_a=aman_u, user_b=kabir_u)
    dm_ar = get_or_create_direct_conversation(user_a=aman_u, user_b=riya_u)
    aman_pilot = get_or_create_pilot_conversation(user=aman_u)

    # First debtor pays via Razorpay -> proof_result in DM + Pilot history, not yet settled.
    mark_share_paid(share=share_k, via=ExpenseShare.PaidVia.RAZORPAY, actor=None)
    receipt_k = Message.objects.get(conversation=dm_ak, kind=Message.Kind.PROOF_RESULT)
    assert receipt_k.dedupe_key == f"paid:{share_k.pk}"
    assert receipt_k.payload["outcome"] == "razorpay"
    assert Message.objects.filter(conversation=aman_pilot, dedupe_key=f"pilot:paid:{share_k.pk}").count() == 1
    assert Message.objects.filter(conversation=aman_pilot, dedupe_key=f"settled:{expense.pk}").count() == 0

    # Last debtor pays via Screenshot -> proof_result(outcome=confirmed) + settled:<expense_id> notice + unread badge.
    mark_share_paid(share=share_r, via=ExpenseShare.PaidVia.SCREENSHOT, actor=aman)
    receipt_r = Message.objects.get(conversation=dm_ar, kind=Message.Kind.PROOF_RESULT)
    assert receipt_r.dedupe_key == f"paid:{share_r.pk}"
    assert receipt_r.payload["outcome"] == "confirmed"

    settled_notice = Message.objects.get(conversation=aman_pilot, dedupe_key=f"settled:{expense.pk}")
    assert "Everyone paid for Dinner (₹500)." == settled_notice.text
    assert unread_count(aman_pilot, aman_u) >= 1

    # Re-invoking notify_share_paid stays idempotent.
    share_r.refresh_from_db()
    dup = notify_share_paid(share=share_r)
    assert dup.pk == receipt_r.pk
    assert Message.objects.filter(conversation=aman_pilot, dedupe_key=f"settled:{expense.pk}").count() == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_confirm_with_same_request_id_creates_one_expense(scenario):
    group, aman, kabir, riya, aman_u, kabir_u, riya_u = scenario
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
    assert (
        Message.objects.filter(
            conversation__in=[
                get_or_create_direct_conversation(user_a=aman_u, user_b=kabir_u),
                get_or_create_direct_conversation(user_a=aman_u, user_b=riya_u),
                get_or_create_pilot_conversation(user=aman_u),
            ]
        ).count()
        == 3
    )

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
    group, aman, kabir, riya, aman_u, kabir_u, riya_u = scenario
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

    real_post_pilot = notify_mod.post_pilot_card
    call_count = 0

    def flaky_post_pilot(**kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("Simulated delivery error")
        return real_post_pilot(**kwargs)

    monkeypatch.setattr(notify_mod, "post_pilot_card", flaky_post_pilot)

    failed_resp = client.post(
        reverse("expenses:expense_confirm", args=[group.pk]),
        {"request_id": str(draft.request_id)},
        secure=True,
    )
    assert failed_resp.status_code == 200
    assert "please retry" in failed_resp.text.lower()
    assert f'value="{draft.request_id}"' in failed_resp.text
    assert "Retry &amp; send requests" in failed_resp.text

    assert not Expense.objects.exists()
    assert not ExpenseShare.objects.exists()
    assert not Message.objects.exists()
    draft.refresh_from_db()
    assert draft.consumed_at is None

    monkeypatch.setattr(notify_mod, "post_pilot_card", real_post_pilot)
    retry_resp = client.post(
        reverse("expenses:expense_confirm", args=[group.pk]),
        {"request_id": str(draft.request_id)},
        secure=True,
    )
    assert retry_resp.status_code == 302
    assert Expense.objects.filter(request_id=draft.request_id).count() == 1
    assert Message.objects.filter(conversation__kind=Conversation.Kind.GROUP, conversation__group=group).count() == 0
    assert Message.objects.filter(conversation__kind=Conversation.Kind.DIRECT).count() == 2
    assert Message.objects.filter(conversation__kind=Conversation.Kind.PILOT).count() == 1

    dup_resp = client.post(
        reverse("expenses:expense_confirm", args=[group.pk]),
        {"request_id": str(draft.request_id)},
        secure=True,
    )
    assert dup_resp.status_code == 302
    assert Expense.objects.filter(request_id=draft.request_id).count() == 1
    assert Message.objects.count() == 3


def test_edit_draft_preserves_values_and_long_member_list_bounds_payer_text(client, scenario):
    group, aman, kabir, riya, aman_u, *_ = scenario
    extra_members = []
    for i in range(9):
        long_name = f"VeryLongMemberDisplayName{i:02d}xyz"
        u = User.objects.create_user(username=f"long{i}", first_name=long_name)
        extra_members.append(join_group(user=u, token=group.invite_token, display_name=long_name))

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
            "title": "Fixed Big Group Dinner Event Across Everyone For Weekend Weekend Weekend Weekend Weekends",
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
    aman_pilot = get_or_create_pilot_conversation(user=aman_u)
    payer_msg = Message.objects.get(conversation=aman_pilot, kind=Message.Kind.PILOT)
    assert len(payer_msg.text) <= 500
    assert "₹1,100" in payer_msg.text
    # Even with an extra-long title + long group name exceeding 500 chars total, summary stays bounded to <= 500 chars.
    group.name = "A" * 95
    group.save(update_fields=["name"])
    long_exp = create_expense(
        group=group,
        payer=aman,
        title="B" * 95,
        total_paise=120_000,
        due_at=datetime(2026, 12, 12, 18, 0, tzinfo=IST),
        participant_ids=[m.pk for m in [kabir, riya, *extra_members]],
        split_mode="equal",
        qr_file=_qr_upload(),
    )
    bounded_msg = Message.objects.get(conversation=aman_pilot, dedupe_key=f"exp:{long_exp.pk}:requested")
    assert len(bounded_msg.text) <= 500
    assert "11 people" in bounded_msg.text
