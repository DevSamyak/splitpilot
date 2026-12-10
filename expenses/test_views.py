from datetime import date, datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image
import pytest

from accounts.models import User
from chat.models import ActivityLog, Message
from chat.services import create_group, join_group
from expenses import clock
from expenses.models import Expense, ExpenseDraft, ExpenseShare
from expenses.services import create_expense

IST = ZoneInfo("Asia/Kolkata")

pytestmark = pytest.mark.django_db


def ist_dt(year: int, month: int, day: int, hour: int = 18, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=IST)


def _sample_qr_upload(name: str = "qr.png") -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (32, 32), color=(0, 100, 100)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


@pytest.fixture(autouse=True)
def isolated_media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def scenario(monkeypatch):
    monkeypatch.setattr(clock.timezone, "now", lambda: ist_dt(2026, 12, 10, 12, 0))
    aman_u = User.objects.create_user(username="aman", first_name="Aman")
    kabir_u = User.objects.create_user(username="kabir", first_name="Kabir")
    riya_u = User.objects.create_user(username="riya", first_name="Riya")
    outsider_u = User.objects.create_user(username="outsider", first_name="Outsider")

    group = create_group(user=aman_u, name="Flatmates", display_name="Aman", payment_mode="demo")
    group.simulated_today = date(2026, 12, 10)
    group.save(update_fields=["simulated_today"])

    aman = group.memberships.get(user=aman_u)
    kabir = join_group(user=kabir_u, token=group.invite_token, display_name="Kabir")
    riya = join_group(user=riya_u, token=group.invite_token, display_name="Riya")
    return {
        "group": group,
        "aman": aman,
        "kabir": kabir,
        "riya": riya,
        "aman_u": aman_u,
        "kabir_u": kabir_u,
        "riya_u": riya_u,
        "outsider_u": outsider_u,
    }


def test_non_member_gets_404_on_all_new_urls(client, scenario):
    group = scenario["group"]
    expense = create_expense(
        group=group, payer=scenario["aman"], title="WiFi", total_paise=12_000,
        due_at=ist_dt(2026, 12, 12, 18, 0), participant_ids=[scenario["kabir"].pk], split_mode="equal",
        qr_file=_sample_qr_upload(),
    )
    draft = ExpenseDraft.objects.create(
        group=group,
        payer=scenario["aman"],
        title="Draft",
        total_paise=10_000,
        due_at=ist_dt(2026, 12, 12, 18, 0),
        split_mode="equal",
        include_payer=True,
        payer_share_paise=5_000,
        participant_shares=[{"member_id": scenario["kabir"].pk, "amount_paise": 5_000}],
        qr_image=_sample_qr_upload("draft.png"),
        qr_sha256="abc",
    )
    urls = [
        ("get", reverse("expenses:dashboard", args=[group.pk])),
        ("get", reverse("expenses:expense_new", args=[group.pk])),
        ("get", reverse("expenses:expense_preview", args=[group.pk, draft.request_id])),
        ("get", reverse("expenses:draft_qr", args=[group.pk, draft.request_id])),
        ("post", reverse("expenses:expense_confirm", args=[group.pk])),
        ("post", reverse("expenses:expense_cancel", args=[group.pk, expense.pk])),
        ("get", reverse("expenses:expense_qr", args=[group.pk, expense.pk])),
        ("post", reverse("chat:update_upi", args=[group.pk])),
    ]

    for method, url in urls:
        resp = getattr(client, method)(url, secure=True)
        assert resp.status_code == 302
        assert "/login/" in resp.url

    client.force_login(scenario["outsider_u"])
    for method, url in urls:
        assert getattr(client, method)(url, secure=True).status_code == 404

    # Another group member (debtor) cannot view or confirm payer's draft.
    client.force_login(scenario["kabir_u"])
    assert client.get(reverse("expenses:expense_preview", args=[group.pk, draft.request_id]), secure=True).status_code == 404
    assert client.get(reverse("expenses:draft_qr", args=[group.pk, draft.request_id]), secure=True).status_code == 404


def test_member_upi_edit_ui_works_and_never_logs_upi_id(client, scenario):
    group = scenario["group"]
    client.force_login(scenario["aman_u"])
    detail_url = reverse("chat:group_detail", args=[group.pk])
    upi_url = reverse("chat:update_upi", args=[group.pk])

    detail = client.get(detail_url, secure=True)
    assert detail.status_code == 200
    assert upi_url in detail.text
    assert reverse("expenses:dashboard", args=[group.pk]) in detail.text
    assert reverse("expenses:expense_new", args=[group.pk]) in detail.text

    bad = client.post(upi_url, {"upi_id": "invalid-vpa"}, HTTP_HX_REQUEST="true", secure=True)
    assert bad.status_code == 200
    assert "name@bank" in bad.text
    scenario["aman"].refresh_from_db()
    assert scenario["aman"].upi_id == ""

    ok_htmx = client.post(upi_url, {"upi_id": "aman@okicici"}, HTTP_HX_REQUEST="true", secure=True)
    assert ok_htmx.status_code == 200
    assert "Saved" in ok_htmx.text
    scenario["aman"].refresh_from_db()
    assert scenario["aman"].upi_id == "aman@okicici"

    log = ActivityLog.objects.get(group=group, action="member_upi_updated")
    assert log.actor == scenario["aman"]
    assert "aman@okicici" not in str(log.details)

    ok_post = client.post(upi_url, {"upi_id": "aman@okicici"}, secure=True)
    assert ok_post.status_code == 302
    assert ActivityLog.objects.filter(group=group, action="member_upi_updated").count() == 1


def test_request_payment_form_happy_path_and_overdue_dashboard(client, scenario, monkeypatch):
    group = scenario["group"]
    aman, kabir, riya = scenario["aman"], scenario["kabir"], scenario["riya"]
    client.force_login(scenario["aman_u"])

    preview_redirect = client.post(
        reverse("expenses:expense_new", args=[group.pk]),
        {
            "title": "Dinner",
            "total_rupees": "500",
            "due_date": "2026-12-10",
            "due_time": "18:00",
            "participants": [str(kabir.pk), str(riya.pk)],
            "split_mode": "equal",
            "include_payer": "on",
            "qr_file": _sample_qr_upload(),
        },
        secure=True,
    )
    assert preview_redirect.status_code == 302
    draft = ExpenseDraft.objects.get(group=group)
    assert preview_redirect.url == reverse("expenses:expense_preview", args=[group.pk, draft.request_id])

    # Before confirmation: nothing sent or persisted in Expense/Message yet.
    assert not Expense.objects.exists()
    assert not Message.objects.exists()

    preview_page = client.get(preview_redirect.url, secure=True)
    assert preview_page.status_code == 200
    assert "Dinner" in preview_page.text
    assert "₹500" in preview_page.text
    assert "₹166.67" in preview_page.text
    assert "10 Dec 2026, 18:00 IST" in preview_page.text
    assert reverse("expenses:draft_qr", args=[group.pk, draft.request_id]) in preview_page.text

    resp = client.post(
        reverse("expenses:expense_confirm", args=[group.pk]),
        {"request_id": str(draft.request_id)},
        secure=True,
    )
    assert resp.status_code == 302
    assert resp.url == reverse("expenses:dashboard", args=[group.pk])

    expense = Expense.objects.get(group=group)
    assert expense.due_at == ist_dt(2026, 12, 10, 18, 0)
    assert list(expense.shares.order_by("pk").values_list("amount_paise", flat=True)) == [16_667, 16_667]
    assert ActivityLog.objects.filter(group=group, action="expense_created").exists()
    # Clean group chat rule: zero group-stream messages created.
    assert not Message.objects.filter(group=group, recipient__isnull=True).exists()

    # Before 18:00 IST on same day -> Pending.
    monkeypatch.setattr(clock.timezone, "now", lambda: ist_dt(2026, 12, 10, 17, 59))
    dash_before = client.get(resp.url, secure=True)
    assert "Dinner" in dash_before.text
    assert "₹500" in dash_before.text
    assert "₹166.67" in dash_before.text
    assert "10 Dec 2026, 18:00 IST" in dash_before.text
    assert "Pending" in dash_before.text
    assert "Has overdue" not in dash_before.text

    # At 18:00 IST on same day -> Overdue.
    monkeypatch.setattr(clock.timezone, "now", lambda: ist_dt(2026, 12, 10, 18, 0))
    client.force_login(scenario["kabir_u"])
    dash_after = client.get(resp.url, secure=True)
    assert "Overdue" in dash_after.text
    assert "Has overdue" in dash_after.text
    assert "Kabir (you)" in dash_after.text
    assert "Cancel expense" not in dash_after.text
    cancel_url = reverse("expenses:expense_cancel", args=[group.pk, expense.pk])
    assert client.post(cancel_url, secure=True).status_code == 403
    expense.refresh_from_db()
    assert expense.status == Expense.Status.OPEN

    client.force_login(scenario["aman_u"])
    assert client.post(cancel_url, secure=True).status_code == 302
    expense.refresh_from_db()
    assert expense.status == Expense.Status.CANCELLED


def test_request_payment_form_rejects_bad_inputs_with_form_errors(client, scenario):
    group = scenario["group"]
    kabir, riya = scenario["kabir"], scenario["riya"]

    other_u = scenario["outsider_u"]
    other_group = create_group(user=other_u, name="Other", display_name="Out", payment_mode="real")
    outsider_member = other_group.memberships.get(user=other_u)

    client.force_login(scenario["aman_u"])
    new_url = reverse("expenses:expense_new", args=[group.pk])

    def base_payload():
        return {
            "title": "Dinner",
            "total_rupees": "500",
            "due_date": "2026-12-12",
            "due_time": "18:00",
            "participants": [str(kabir.pk), str(riya.pk)],
            "split_mode": "equal",
            "include_payer": "on",
            "qr_file": _sample_qr_upload(),
        }

    bad_cases = [
        {**base_payload(), "participants": [str(outsider_member.pk)]},
        {**base_payload(), "due_date": "2026-12-09"},
        {**base_payload(), "due_date": "2026-12-10", "due_time": "11:59"},
        {**base_payload(), "due_time": ""},
        {**base_payload(), "total_rupees": "0"},
        {**base_payload(), "total_rupees": "12.345"},
        {
            "title": "Dinner",
            "total_rupees": "500",
            "due_date": "2026-12-12",
            "due_time": "18:00",
            "participants": [str(kabir.pk), str(riya.pk)],
            "split_mode": "equal",
            "include_payer": "on",
            # Missing QR for new request
        },
        {
            **base_payload(),
            "qr_file": SimpleUploadedFile("bad.txt", b"hello", content_type="text/plain"),
        },
        {
            **base_payload(),
            "split_mode": "custom",
            f"custom_amount_{kabir.pk}": "200",
            f"custom_amount_{riya.pk}": "200",
            "payer_amount_rupees": "50",
        },
    ]

    for payload in bad_cases:
        resp = client.post(new_url, payload, secure=True)
        assert resp.status_code == 200
        assert not resp.context["form"].is_valid()

    assert not ExpenseDraft.objects.exists()
    assert not Expense.objects.exists()


def test_request_payment_form_accepts_valid_custom_split_and_empty_group_message(client, scenario):
    group = scenario["group"]
    kabir, riya = scenario["kabir"], scenario["riya"]
    client.force_login(scenario["aman_u"])

    preview_redirect = client.post(
        reverse("expenses:expense_new", args=[group.pk]),
        {
            "title": "Snacks",
            "total_rupees": "300",
            "due_date": "2026-12-12",
            "due_time": "18:00",
            "participants": [str(kabir.pk), str(riya.pk)],
            "split_mode": "custom",
            "include_payer": "on",
            "payer_amount_rupees": "50",
            f"custom_amount_{kabir.pk}": "150",
            f"custom_amount_{riya.pk}": "100",
            "qr_file": _sample_qr_upload(),
        },
        secure=True,
    )
    assert preview_redirect.status_code == 302
    draft = ExpenseDraft.objects.get(group=group)

    resp = client.post(
        reverse("expenses:expense_confirm", args=[group.pk]),
        {"request_id": str(draft.request_id)},
        secure=True,
    )
    assert resp.status_code == 302
    shares = list(ExpenseShare.objects.order_by("pk").values_list("amount_paise", flat=True))
    assert shares == [15_000, 10_000]

    solo_group = create_group(user=scenario["outsider_u"], name="Solo", display_name="Solo", payment_mode="demo")
    client.force_login(scenario["outsider_u"])
    solo_form = client.get(reverse("expenses:expense_new", args=[solo_group.pk]), secure=True)
    assert solo_form.status_code == 200
    assert "Invite at least one person" in solo_form.text
