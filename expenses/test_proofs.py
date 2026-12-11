from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from threading import Barrier
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connections, transaction
from django.test import Client, override_settings
from django.urls import reverse
from PIL import Image

from accounts.models import User
from chat.models import ActivityLog, Message
from chat.selectors import (
    group_messages,
    messages as conversation_messages,
    unread_count,
)
from chat.services import (
    create_group,
    get_or_create_direct_conversation,
    get_or_create_pilot_conversation,
    join_group,
    update_upi_id,
)
from expenses.models import Expense, ExpenseShare, PaymentProof
from expenses.selectors import attach_conversation_cards, attach_pilot_cards
from expenses.services import (
    DuplicateProofError,
    InvalidExpenseState,
    NotExpensePayer,
    NotShareDebtor,
    ProofError,
    confirm_payment_proof,
    create_expense,
    mark_share_paid,
    reject_payment_proof,
    revert_share,
    submit_payment_proof,
)
from expenses.splits import upi_link
from expenses.uploads import InvalidUpload

IST = ZoneInfo("Asia/Kolkata")
pytestmark = pytest.mark.django_db


def _img_file(color=(20, 120, 110), fmt="PNG", name="proof.png", size=(40, 40)):
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    content_type = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}[fmt]
    return SimpleUploadedFile(name, buf.getvalue(), content_type=content_type)


@pytest.fixture
def setup_group(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    aman_u = User.objects.create_user(username="aman", password="pw", first_name="Aman")
    kabir_u = User.objects.create_user(username="kabir", password="pw", first_name="Kabir")
    riya_u = User.objects.create_user(username="riya", password="pw", first_name="Riya")
    meera_u = User.objects.create_user(username="meera", password="pw", first_name="Meera")

    group = create_group(user=aman_u, name="Goa Trip", display_name="Aman", payment_mode="real")
    aman = group.memberships.get(user=aman_u)
    kabir = join_group(user=kabir_u, token=group.invite_token, display_name="Kabir")
    riya = join_group(user=riya_u, token=group.invite_token, display_name="Riya")
    update_upi_id(member=aman, upi_id="aman@okaxis")

    expense = create_expense(
        group=group,
        payer=aman,
        title="Beach Dinner",
        total_paise=30_000,
        due_at=datetime(2026, 12, 18, 18, 0, tzinfo=IST),
        participant_ids=[kabir.pk, riya.pk],
        split_mode="equal",
        qr_file=_img_file(color=(10, 80, 90), name="qr.png"),
    )
    kabir_share = expense.shares.get(member=kabir)
    riya_share = expense.shares.get(member=riya)
    return {
        "group": group,
        "expense": expense,
        "aman_u": aman_u,
        "kabir_u": kabir_u,
        "riya_u": riya_u,
        "meera_u": meera_u,
        "aman": aman,
        "kabir": kabir,
        "riya": riya,
        "kabir_share": kabir_share,
        "riya_share": riya_share,
    }


def test_upi_link_formats_exact_paise_and_renders_on_cards(setup_group):
    s = setup_group
    share = s["kabir_share"]
    share.amount_paise = 16_667
    share.save(update_fields=["amount_paise"])

    uri = upi_link(share)
    parsed = urlsplit(uri)
    params = parse_qs(parsed.query)
    assert parsed.scheme == "upi"
    assert parsed.netloc == "pay"
    assert params["pa"] == ["aman@okaxis"]
    assert params["pn"] == ["Aman"]
    assert params["am"] == ["166.67"]
    assert params["cu"] == ["INR"]
    assert params["tn"] == ["Beach Dinner"]

    # Missing UPI ID -> empty string
    s["aman"].upi_id = ""
    s["aman"].save(update_fields=["upi_id"])
    s["expense"].upi_uri = ""
    s["expense"].save(update_fields=["upi_uri"])
    share.refresh_from_db()
    assert upi_link(share) == ""

    # Restore UPI ID and verify HTML output on DM & dashboard
    s["aman"].upi_id = "aman@okaxis"
    s["aman"].save(update_fields=["upi_id"])
    client = Client()
    client.force_login(s["kabir_u"])
    dm = get_or_create_direct_conversation(user_a=s["aman_u"], user_b=s["kabir_u"])
    dm_resp = client.get(reverse("chat:chat_detail", args=[dm.pk]), secure=True)
    assert "Open in UPI app" in dm_resp.text
    assert "upi://pay?" in dm_resp.text
    dash_resp = client.get(reverse("expenses:dashboard", args=[s["group"].pk]), secure=True)
    assert "Open in UPI app" in dash_resp.text
    assert "Upload screenshot" in dash_resp.text


def test_submit_confirm_idempotent_and_strict_permissions(setup_group):
    s = setup_group
    group = s["group"]
    kabir_share = s["kabir_share"]
    riya_share = s["riya_share"]
    dm_ak = get_or_create_direct_conversation(user_a=s["aman_u"], user_b=s["kabir_u"])
    aman_pilot = get_or_create_pilot_conversation(user=s["aman_u"])

    # Wrong debtor cannot submit on Kabir's share.
    with pytest.raises(NotShareDebtor):
        submit_payment_proof(
            share=kabir_share,
            actor=s["riya"],
            uploaded_file=_img_file(color=(250, 10, 10)),
        )

    # Corrupt file / non-image / oversized fails cleanly.
    with pytest.raises(InvalidUpload):
        submit_payment_proof(
            share=kabir_share,
            actor=s["kabir"],
            uploaded_file=SimpleUploadedFile("bad.png", b"not-an-image", content_type="image/png"),
        )
    with pytest.raises(InvalidUpload):
        submit_payment_proof(
            share=kabir_share,
            actor=s["kabir"],
            uploaded_file=_img_file(fmt="GIF", name="anim.gif"),
        )

    proof = submit_payment_proof(
        share=kabir_share,
        actor=s["kabir"],
        uploaded_file=_img_file(color=(250, 10, 10), name="gpay.png"),
        note="Sent via GPay",
    )
    kabir_share.refresh_from_db()
    assert kabir_share.status == ExpenseShare.Status.AWAITING_REVIEW
    assert proof.verdict == PaymentProof.Verdict.AWAITING_REVIEW
    assert len(proof.image_sha256) == 64

    # Cannot submit a second proof while one is awaiting review.
    with pytest.raises(InvalidExpenseState):
        submit_payment_proof(
            share=kabir_share,
            actor=s["kabir"],
            uploaded_file=_img_file(color=(10, 250, 10), name="second.png"),
        )

    # DB constraint prevents duplicate awaiting_review proof rows directly.
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            PaymentProof.objects.create(
                share=kabir_share,
                image=proof.image,
                image_sha256="b" * 64,
                verdict=PaymentProof.Verdict.AWAITING_REVIEW,
            )

    # Duplicate hash across shares fails without leaking whose share matched.
    with pytest.raises(DuplicateProofError) as dup_exc:
        submit_payment_proof(
            share=riya_share,
            actor=s["riya"],
            uploaded_file=_img_file(color=(250, 10, 10), name="copy.png"),
        )
    assert "Kabir" not in str(dup_exc.value)
    assert "Beach Dinner" not in str(dup_exc.value)

    # Protected proof image access: Kabir & Aman get 200; Riya & Meera get 404.
    img_url = reverse("expenses:proof_image", args=[group.pk, proof.pk])
    client = Client()

    client.force_login(s["kabir_u"])
    k_img = client.get(img_url, secure=True)
    assert k_img.status_code == 200
    assert k_img["Cache-Control"] == "private, no-store"
    assert k_img["X-Content-Type-Options"] == "nosniff"

    client.force_login(s["riya_u"])
    assert client.get(img_url, secure=True).status_code == 404

    client.force_login(s["meera_u"])
    assert client.get(img_url, secure=True).status_code == 404

    # Group chat stays completely clean.
    assert group_messages(group) == []

    # Payer sees confirm/reject controls in DM and Needs you item in Pilot.
    client.force_login(s["aman_u"])
    assert client.get(img_url, secure=True).status_code == 200
    dm_page = client.get(reverse("chat:chat_detail", args=[dm_ak.pk]), secure=True)
    assert "Confirm receipt" in dm_page.text
    assert "Reject screenshot" in dm_page.text
    assert img_url in dm_page.text

    pilot_msgs = conversation_messages(aman_pilot)
    attach_pilot_cards(viewer=s["aman_u"], messages=pilot_msgs)
    assert any(m.pilot_note_card.category == "needs_you" for m in pilot_msgs)

    # Riya cannot confirm or reject Aman's expense proof.
    client.force_login(s["riya_u"])
    assert (
        client.post(reverse("expenses:proof_confirm", args=[group.pk, proof.pk]), secure=True).status_code
        == 403
    )
    assert (
        client.post(
            reverse("expenses:proof_reject", args=[group.pk, proof.pk]),
            {"reason": "Wrong"},
            secure=True,
        ).status_code
        == 403
    )

    # Settle remaining share first so confirming Kabir's proof settles the entire expense
    # and triggers Pilot's "Everyone paid" settled notice.
    mark_share_paid(share=riya_share, via=ExpenseShare.PaidVia.MANUAL, actor=s["aman"])

    # Aman confirms via POST -> settled share, receipt card, expense settled, idempotent retry.
    client.force_login(s["aman_u"])
    resp = client.post(reverse("expenses:proof_confirm", args=[group.pk, proof.pk]), secure=True)
    assert resp.status_code == 302

    proof.refresh_from_db()
    kabir_share.refresh_from_db()
    assert proof.verdict == PaymentProof.Verdict.CONFIRMED
    assert proof.reviewed_by_id == s["aman"].pk
    assert kabir_share.status == ExpenseShare.Status.PAID
    assert kabir_share.paid_via == ExpenseShare.PaidVia.SCREENSHOT

    msg_count_before = len(conversation_messages(dm_ak))
    confirm_payment_proof(proof=proof, actor=s["aman"])
    assert len(conversation_messages(dm_ak)) == msg_count_before
    assert ActivityLog.objects.filter(group=group, action="payment_proof_confirmed").count() == 1

    s["expense"].refresh_from_db()
    assert s["expense"].status == Expense.Status.SETTLED
    assert any(m.dedupe_key == f"settled:{s['expense'].pk}" for m in conversation_messages(aman_pilot))


def test_reject_reupload_and_max_attempts(setup_group):
    s = setup_group
    group = s["group"]
    share = s["kabir_share"]
    dm_ak = get_or_create_direct_conversation(user_a=s["aman_u"], user_b=s["kabir_u"])

    with override_settings(PROOF_MAX_ATTEMPTS=2):
        proof1 = submit_payment_proof(
            share=share,
            actor=s["kabir"],
            uploaded_file=_img_file(color=(100, 100, 100), name="p1.png"),
        )

        # Blank rejection reason fails cleanly.
        with pytest.raises(ProofError):
            reject_payment_proof(proof=proof1, actor=s["aman"], reason="   ")

        reject_payment_proof(proof=proof1, actor=s["aman"], reason="Wrong amount")
        proof1.refresh_from_db()
        share.refresh_from_db()
        assert proof1.verdict == PaymentProof.Verdict.REJECTED
        assert proof1.reasons == ["Wrong amount"]
        assert share.status == ExpenseShare.Status.PENDING
        assert unread_count(dm_ak, s["kabir_u"]) >= 1

        # Idempotent repeat rejection creates no duplicate message or log.
        count_before = len(conversation_messages(dm_ak))
        reject_payment_proof(proof=proof1, actor=s["aman"], reason="Wrong amount")
        assert len(conversation_messages(dm_ak)) == count_before

        # Group dashboard must not leak rejection reason or proof image URL to Riya.
        client = Client()
        client.force_login(s["riya_u"])
        dash = client.get(reverse("expenses:dashboard", args=[group.pk]), secure=True)
        assert "Wrong amount" not in dash.text
        assert reverse("expenses:proof_image", args=[group.pk, proof1.pk]) not in dash.text

        # Second attempt allowed; same hash on same share rejected cleanly before using an attempt.
        with pytest.raises(DuplicateProofError):
            submit_payment_proof(
                share=share,
                actor=s["kabir"],
                uploaded_file=_img_file(color=(100, 100, 100), name="p1_again.png"),
            )

        proof2 = submit_payment_proof(
            share=share,
            actor=s["kabir"],
            uploaded_file=_img_file(color=(120, 140, 160), name="p2.png"),
        )
        reject_payment_proof(proof=proof2, actor=s["aman"], reason="Unclear screenshot")

        # Third attempt blocked by PROOF_MAX_ATTEMPTS=2.
        with pytest.raises(ProofError, match="Maximum of 2 screenshot attempts"):
            submit_payment_proof(
                share=share,
                actor=s["kabir"],
                uploaded_file=_img_file(color=(200, 210, 220), name="p3.png"),
            )

        client.force_login(s["kabir_u"])
        dm_resp = client.get(reverse("chat:chat_detail", args=[dm_ak.pk]), secure=True)
        assert "Max proof attempts reached (2/2)" in dm_resp.text


def test_razorpay_settlement_closes_awaiting_proof_and_blocks_late_review(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    aman_u = User.objects.create_user(username="aman_d", password="pw", first_name="Aman")
    kabir_u = User.objects.create_user(username="kabir_d", password="pw", first_name="Kabir")
    riya_u = User.objects.create_user(username="riya_d", password="pw", first_name="Riya")
    group = create_group(user=aman_u, name="Demo Trip", display_name="Aman", payment_mode="demo")
    aman = group.memberships.get(user=aman_u)
    kabir = join_group(user=kabir_u, token=group.invite_token, display_name="Kabir")
    riya = join_group(user=riya_u, token=group.invite_token, display_name="Riya")
    expense = create_expense(
        group=group,
        payer=aman,
        title="Cab Ride",
        total_paise=20_000,
        due_at=datetime(2026, 12, 18, 18, 0, tzinfo=IST),
        participant_ids=[kabir.pk, riya.pk],
        split_mode="equal",
        qr_file=_img_file(color=(15, 75, 85), name="qr_demo.png"),
    )
    kabir_share = expense.shares.get(member=kabir)
    riya_share = expense.shares.get(member=riya)

    proof = submit_payment_proof(
        share=kabir_share,
        actor=kabir,
        uploaded_file=_img_file(color=(90, 200, 120), name="race.png"),
    )

    # Razorpay webhook settles the share while proof was awaiting review.
    mark_share_paid(share=kabir_share, via=ExpenseShare.PaidVia.RAZORPAY, actor=None)
    proof.refresh_from_db()
    kabir_share.refresh_from_db()
    assert kabir_share.status == ExpenseShare.Status.PAID
    assert kabir_share.paid_via == ExpenseShare.PaidVia.RAZORPAY
    assert proof.verdict == PaymentProof.Verdict.REJECTED

    # Late confirm or reject clicks from payer cannot overwrite Razorpay settlement.
    with pytest.raises(InvalidExpenseState):
        confirm_payment_proof(proof=proof, actor=aman)
    with pytest.raises(InvalidExpenseState):
        reject_payment_proof(proof=proof, actor=aman, reason="Too late")

    # Reverting an awaiting_review share closes open proof so debtor can submit later.
    proof_riya = submit_payment_proof(
        share=riya_share,
        actor=riya,
        uploaded_file=_img_file(color=(150, 90, 210), name="riya1.png"),
    )
    revert_share(share=riya_share, actor=aman)
    proof_riya.refresh_from_db()
    assert proof_riya.verdict == PaymentProof.Verdict.REJECTED
    proof_riya_2 = submit_payment_proof(
        share=riya_share,
        actor=riya,
        uploaded_file=_img_file(color=(160, 95, 220), name="riya2.png"),
    )
    assert proof_riya_2.verdict == PaymentProof.Verdict.AWAITING_REVIEW


def test_dm_upload_post_view_rejects_bad_upload_and_flashes_error(setup_group):
    s = setup_group
    client = Client()
    client.force_login(s["kabir_u"])
    dm_ak = get_or_create_direct_conversation(user_a=s["aman_u"], user_b=s["kabir_u"])
    submit_url = reverse("expenses:share_proof_submit", args=[s["group"].pk, s["kabir_share"].pk])

    bad_resp = client.post(
        submit_url,
        {"screenshot": SimpleUploadedFile("bad.txt", b"hello", content_type="text/plain")},
        follow=True,
        secure=True,
    )
    assert bad_resp.status_code == 200
    assert "Upload a valid PNG, JPEG, or WebP image." in bad_resp.text

    ok_resp = client.post(
        submit_url,
        {"screenshot": _img_file(color=(30, 60, 90), name="good.webp", fmt="WEBP"), "note": "Paid on PhonePe"},
        follow=True,
        secure=True,
    )
    assert ok_resp.status_code == 200
    assert ok_resp.request["PATH_INFO"] == reverse("chat:chat_detail", args=[dm_ak.pk])
    assert "Paid on PhonePe" in ok_resp.text
    assert "Waiting for Aman to confirm your payment" in ok_resp.text

    msgs = conversation_messages(dm_ak)
    attach_conversation_cards(viewer=s["kabir_u"], conversation=dm_ak, messages=msgs)
    assert any(m.kind == Message.Kind.PROOF and m.proof_card is not None for m in msgs)


@pytest.mark.django_db(transaction=True)
def test_concurrent_proof_upload_allows_only_one_awaiting_proof(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    aman_u = User.objects.create_user(username="aman_r", password="pw", first_name="Aman")
    kabir_u = User.objects.create_user(username="kabir_r", password="pw", first_name="Kabir")
    group = create_group(user=aman_u, name="Race Group", display_name="Aman", payment_mode="real")
    aman = group.memberships.get(user=aman_u)
    kabir = join_group(user=kabir_u, token=group.invite_token, display_name="Kabir")
    expense = create_expense(
        group=group,
        payer=aman,
        title="Snacks",
        total_paise=10_000,
        due_at=datetime(2026, 12, 18, 18, 0, tzinfo=IST),
        participant_ids=[kabir.pk],
        split_mode="equal",
        qr_file=_img_file(color=(5, 5, 5), name="qr.png"),
    )
    share = expense.shares.get(member=kabir)
    barrier = Barrier(2)

    def _upload(color):
        connections.close_all()
        try:
            barrier.wait(timeout=5)
            submit_payment_proof(
                share=share,
                actor=kabir,
                uploaded_file=_img_file(color=color, name=f"race_{color[0]}.png"),
            )
            return "ok"
        except (InvalidExpenseState, IntegrityError):
            return "blocked"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_upload, (11, 22, 33))
        f2 = pool.submit(_upload, (44, 55, 66))
        outcomes = sorted([f1.result(), f2.result()])

    assert outcomes == ["blocked", "ok"]
    assert PaymentProof.objects.filter(share=share, verdict=PaymentProof.Verdict.AWAITING_REVIEW).count() == 1
