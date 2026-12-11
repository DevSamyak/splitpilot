from datetime import timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from PIL import Image
import pytest

from chat.models import Conversation, Group, Membership, Message
from chat.services import create_group, join_group
from expenses import clock
from expenses.models import Expense, ExpenseProposal, ExpenseShare, ReminderLog
from expenses.proposals import (
    NotProposalParticipant,
    cancel_proposal,
    create_expense_proposal,
    finalize_due_proposals,
    finalize_proposal,
    respond_to_proposal,
    set_preferred_payment_method,
    set_reminder_lead_time,
    start_proposal_consent,
)
from expenses.reminders import advance_demo_clock, send_reminders
from expenses.services import NotExpensePayer

User = get_user_model()


def _make_png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (64, 64), color=(15, 118, 110)).save(buf, format="PNG")
    return buf.getvalue()


def _make_group_with_members():
    u_riya = User.objects.create_user(username="riya_p", first_name="Riya", password="pw")
    u_aman = User.objects.create_user(username="aman_p", first_name="Aman", password="pw")
    u_kabir = User.objects.create_user(username="kabir_p", first_name="Kabir", password="pw")
    u_neha = User.objects.create_user(username="neha_p", first_name="Neha", password="pw")

    group = create_group(name="Goa Dinner", user=u_riya, display_name="Riya", payment_mode=Group.PaymentMode.DEMO)
    riya = Membership.objects.get(group=group, user=u_riya)
    aman = join_group(token=group.invite_token, user=u_aman, display_name="Aman")
    kabir = join_group(token=group.invite_token, user=u_kabir, display_name="Kabir")
    neha = join_group(token=group.invite_token, user=u_neha, display_name="Neha")
    return group, riya, aman, kabir, neha


@pytest.mark.django_db
def test_consent_flow_auto_finalizes_when_all_reply_and_excludes_no():
    group, riya, aman, kabir, _neha = _make_group_with_members()
    due_at = clock.now(group) + timedelta(hours=3)
    qr = SimpleUploadedFile("qr.png", _make_png_bytes(), content_type="image/png")

    proposal = create_expense_proposal(
        group=group,
        payer=riya,
        title="Dinner",
        total_paise=60000,
        due_at=due_at,
        participant_ids=[aman.pk, kabir.pk],
        include_payer=True,
        qr_file=qr,
        heads_up_minutes=20,
    )
    assert Expense.objects.count() == 0

    group_conv = Conversation.objects.get(kind=Conversation.Kind.GROUP, group=group)
    assert Message.objects.filter(conversation=group_conv, sender__isnull=True).count() == 0

    start_proposal_consent(proposal=proposal, actor=riya, response_minutes=15)
    assert Message.objects.filter(kind=Message.Kind.CONSENT_REQUEST).count() == 2
    assert Message.objects.filter(conversation=group_conv).count() == 0

    # Aman says Yes, Kabir says No -> everyone replied -> auto-finalizes for Riya + Aman only (₹300 each)
    respond_to_proposal(proposal_id=proposal.pk, actor=aman, decision="yes")
    proposal.refresh_from_db()
    assert proposal.status == ExpenseProposal.Status.COLLECTING_CONSENT

    respond_to_proposal(proposal_id=proposal.pk, actor=kabir, decision="no")
    proposal.refresh_from_db()
    assert proposal.status == ExpenseProposal.Status.CONFIRMED
    assert proposal.created_expense_id is not None

    expense = proposal.created_expense
    assert expense.heads_up_minutes == 20
    shares = list(expense.shares.order_by("pk"))
    assert len(shares) == 1
    assert shares[0].member_id == aman.pk
    assert shares[0].amount_paise == 30000


@pytest.mark.django_db
def test_non_responder_included_when_consent_cutoff_reaches():
    group, riya, aman, kabir, neha = _make_group_with_members()
    now_ist = clock.now(group)
    due_at = now_ist + timedelta(hours=2)
    proposal = create_expense_proposal(
        group=group,
        payer=riya,
        title="Cab",
        total_paise=90000,
        due_at=due_at,
        participant_ids=[aman.pk, kabir.pk, neha.pk],
        include_payer=False,
    )
    start_proposal_consent(proposal=proposal, actor=riya, response_minutes=15)

    # Aman responds Yes, Kabir responds No, Neha ignores (pending)
    respond_to_proposal(proposal_id=proposal.pk, actor=aman, decision="yes")
    respond_to_proposal(proposal_id=proposal.pk, actor=kabir, decision="no")
    proposal.refresh_from_db()
    assert proposal.status == ExpenseProposal.Status.COLLECTING_CONSENT

    # Advance clock past the 15-minute response window (two 10-minute ticks)
    advance_demo_clock(group=group, actor_user=riya.user, step="10m")
    advance_demo_clock(group=group, actor_user=riya.user, step="10m")

    proposal.refresh_from_db()
    assert proposal.status == ExpenseProposal.Status.CONFIRMED
    debtor_amounts = {
        s.member_id: s.amount_paise for s in proposal.created_expense.shares.all()
    }
    # Neha did not respond before deadline so she IS included alongside Aman -> ₹450 each
    assert debtor_amounts == {aman.pk: 45000, neha.pk: 45000}


@pytest.mark.django_db
def test_all_opt_out_cancels_proposal_without_creating_expense():
    group, riya, aman, _kabir, _neha = _make_group_with_members()
    proposal = create_expense_proposal(
        group=group,
        payer=riya,
        title="Snacks",
        total_paise=20000,
        due_at=clock.now(group) + timedelta(hours=1),
        participant_ids=[aman.pk],
        include_payer=True,
    )
    start_proposal_consent(proposal=proposal, actor=riya, response_minutes=10)
    respond_to_proposal(proposal_id=proposal.pk, actor=aman, decision="no")

    proposal.refresh_from_db()
    assert proposal.status == ExpenseProposal.Status.CANCELLED
    assert proposal.created_expense is None
    assert Expense.objects.count() == 0
    assert Message.objects.filter(dedupe_key=f"proposal:{proposal.pk}:no_debtors").exists()


@pytest.mark.django_db
def test_custom_heads_up_minutes_per_expense_and_per_share_reminder():
    group, riya, aman, kabir, _neha = _make_group_with_members()
    start_now = timezone.localtime(clock.now(group), clock.ist_timezone()).replace(second=0, microsecond=0)
    group.simulated_now = start_now
    group.simulated_today = start_now.date()
    group.save(update_fields=["simulated_now", "simulated_today"])

    due_at = start_now + timedelta(minutes=30)
    proposal = create_expense_proposal(
        group=group,
        payer=riya,
        title="Lunch",
        total_paise=30000,
        due_at=due_at,
        participant_ids=[aman.pk, kabir.pk],
        include_payer=True,
        heads_up_minutes=10,
    )
    expense = finalize_proposal(proposal=proposal, actor=riya, direct_confirm=True)
    aman_share = ExpenseShare.objects.get(expense=expense, member=aman)
    kabir_share = ExpenseShare.objects.get(expense=expense, member=kabir)

    # Aman asks Pilot to remind him 25 minutes before deadline
    set_reminder_lead_time(actor=aman, minutes_before=25, share_id=aman_share.pk)

    # At T+10 min (20 min before due): Aman gets his heads-up (<=25 min), Kabir does not (still >10 min)
    advance_demo_clock(group=group, actor_user=riya.user, step="10m")
    assert ReminderLog.objects.filter(share=aman_share, kind=ReminderLog.Kind.HEADS_UP).count() == 1
    assert ReminderLog.objects.filter(share=kabir_share, kind=ReminderLog.Kind.HEADS_UP).count() == 0

    # At T+20 min (10 min before due): Kabir gets his heads-up, Aman doesn't duplicate
    advance_demo_clock(group=group, actor_user=riya.user, step="10m")
    assert ReminderLog.objects.filter(share=aman_share, kind=ReminderLog.Kind.HEADS_UP).count() == 1
    assert ReminderLog.objects.filter(share=kabir_share, kind=ReminderLog.Kind.HEADS_UP).count() == 1


@pytest.mark.django_db
def test_proposal_permissions_and_payment_preferences(client):
    group, riya, aman, _kabir, neha = _make_group_with_members()
    proposal = create_expense_proposal(
        group=group,
        payer=riya,
        title="Coffee",
        total_paise=20000,
        due_at=clock.now(group) + timedelta(hours=2),
        participant_ids=[aman.pk],
    )

    with pytest.raises(NotExpensePayer):
        start_proposal_consent(proposal=proposal, actor=aman)
    with pytest.raises(NotExpensePayer):
        cancel_proposal(proposal=proposal, actor=aman)

    start_proposal_consent(proposal=proposal, actor=riya)
    with pytest.raises(NotProposalParticipant):
        respond_to_proposal(proposal_id=proposal.pk, actor=neha, decision="yes")

    set_preferred_payment_method(member=aman, method=Membership.PreferredPaymentMethod.RAZORPAY_DEMO)
    aman.refresh_from_db()
    assert aman.preferred_payment_method == "razorpay_demo"

    # HTTP authorization check on proposal ask & respond
    client.force_login(aman.user)
    resp_ask = client.post(reverse("expenses:proposal_ask_consent", args=[group.pk, proposal.pk]))
    assert resp_ask.status_code == 403

    resp_yes = client.post(
        reverse("expenses:proposal_respond", args=[group.pk, proposal.pk]),
        {"decision": "yes"},
    )
    assert resp_yes.status_code == 302
    proposal.refresh_from_db()
    assert proposal.status == ExpenseProposal.Status.CONFIRMED

    # Non-member cannot touch endpoints
    outsider = User.objects.create_user(username="outsider_p", first_name="Out", password="pw")
    client.force_login(outsider)
    assert (
        client.post(reverse("expenses:proposal_respond", args=[group.pk, proposal.pk]), {"decision": "no"}).status_code
        == 404
    )
    assert send_reminders(group=group).total_sent == 0
    assert finalize_due_proposals(group=group) == 0
