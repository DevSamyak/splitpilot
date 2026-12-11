from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
import pytest

from agent.deadlines import parse_deadline_text, parse_rupees_to_paise
from agent.graph import process_pilot_command
from agent.llm import AgentExtractionError, ExtractedCommand, FakeTextExtractor
from agent.models import AgentRunLog
from agent.voice import FakeVoiceTranscriber
from agent.views import chat_voice_command, pilot_voice_command
from chat.models import Conversation, Group, Membership, Message
from chat.services import (
    create_group,
    get_or_create_direct_conversation,
    get_or_create_pilot_conversation,
    join_group,
    post_conversation_message,
)
from expenses import clock
from expenses.models import Expense, ExpenseProposal, ExpenseShare
from expenses.proposals import set_preferred_payment_method
from expenses.services import create_expense

User = get_user_model()


class _FakeProvider:
    def create_link(self, *, amount_paise: int, reference_id: str, description: str, callback_url: str):
        return f"plink_{reference_id}", f"https://rzp.io/i/{reference_id}"


def _setup_group():
    riya_u = User.objects.create_user(username="riya_a", first_name="Riya", password="pw")
    aman_u = User.objects.create_user(username="aman_a", first_name="Aman", password="pw")
    kabir_u = User.objects.create_user(username="kabir_a", first_name="Kabir", password="pw")

    group = create_group(name="Trip", user=riya_u, display_name="Riya", payment_mode=Group.PaymentMode.DEMO)
    riya = Membership.objects.get(group=group, user=riya_u)
    aman = join_group(token=group.invite_token, user=aman_u, display_name="Aman")
    kabir = join_group(token=group.invite_token, user=kabir_u, display_name="Kabir")
    group_conv = Conversation.objects.get(kind=Conversation.Kind.GROUP, group=group)
    return group, group_conv, riya, aman, kabir


def test_parse_rupees_and_deadlines():
    assert parse_rupees_to_paise("500") == 50000
    assert parse_rupees_to_paise("₹1,250.50") == 125050
    assert parse_rupees_to_paise("0") is None
    assert parse_rupees_to_paise("abc") is None

    tz = clock.ist_timezone()
    ref = timezone.make_aware(timezone.datetime(2026, 12, 10, 14, 0), tz)
    dt_tmrw = parse_deadline_text("tomorrow 6pm", reference_now=ref)
    assert dt_tmrw is not None
    assert timezone.localtime(dt_tmrw, tz).day == 11
    assert timezone.localtime(dt_tmrw, tz).hour == 18

    dt_rel = parse_deadline_text("in 45 minutes", reference_now=ref)
    assert dt_rel is not None
    assert dt_rel == ref + timedelta(minutes=45)


@pytest.mark.django_db
def test_agent_proposes_without_creating_expense_and_keeps_group_clean():
    group, group_conv, riya, aman, kabir = _setup_group()
    extractor = FakeTextExtractor(
        {
            "@pilot I paid ₹500 for dinner for Aman and Kabir, deadline tomorrow 6pm, remind 25 minutes before": ExtractedCommand(
                intent="create_expense",
                title="Dinner",
                amount_text="500",
                per_person=False,
                participant_names=["Aman", "Kabir"],
                excludes_payer=False,
                deadline_text="tomorrow 6pm",
                heads_up_minutes=25,
            )
        }
    )

    msg = post_conversation_message(
        conversation=group_conv,
        sender=riya.user,
        text="@pilot I paid ₹500 for dinner for Aman and Kabir, deadline tomorrow 6pm, remind 25 minutes before",
    )
    outcome = process_pilot_command(
        user=riya.user,
        conversation=group_conv,
        text=msg.text,
        source_message=msg,
        extractor=extractor,
    )

    assert outcome.status == AgentRunLog.Status.PROPOSED
    assert outcome.proposal_id is not None
    # Guardrail: zero Expense rows exist until Confirm button is clicked
    assert Expense.objects.count() == 0
    assert ExpenseProposal.objects.filter(pk=outcome.proposal_id, heads_up_minutes=25, total_paise=50000).exists()

    # Group chat stays human-only (only the user's message, zero Pilot cards)
    assert Message.objects.filter(conversation=group_conv, sender__isnull=True).count() == 0

    pilot_conv = get_or_create_pilot_conversation(user=riya.user)
    proposal_msg = Message.objects.filter(conversation=pilot_conv, kind=Message.Kind.EXPENSE_CARD).first()
    assert proposal_msg is not None
    assert proposal_msg.payload["proposal_id"] == outcome.proposal_id


@pytest.mark.django_db
def test_agent_unknown_name_ambiguous_name_and_malformed_llm_fallback():
    group, group_conv, riya, _aman, _kabir = _setup_group()
    u_amandeep = User.objects.create_user(username="amandeep_a", first_name="Amandeep", password="pw")
    join_group(token=group.invite_token, user=u_amandeep, display_name="Amandeep")
    pilot_conv = get_or_create_pilot_conversation(user=riya.user)

    # Ambiguous prefix match: "Am" -> Aman & Amandeep
    amb_outcome = process_pilot_command(
        user=riya.user,
        conversation=group_conv,
        text="@pilot paid 300 for lunch for Am",
        extractor=FakeTextExtractor(
            {
                "@pilot paid 300 for lunch for Am": ExtractedCommand(
                    intent="create_expense",
                    title="Lunch",
                    amount_text="300",
                    participant_names=["Am"],
                    deadline_text="tomorrow 6pm",
                )
            }
        ),
    )
    assert amb_outcome.status == AgentRunLog.Status.CLARIFY
    assert "Aman, Amandeep" in amb_outcome.reply_text
    assert ExpenseProposal.objects.count() == 0

    # Malformed / unavailable LLM -> clean clarification in Pilot thread
    err_outcome = process_pilot_command(
        user=riya.user,
        conversation=group_conv,
        text="@pilot broken",
        extractor=FakeTextExtractor({"@pilot broken": AgentExtractionError("Malformed JSON")}),
    )
    assert err_outcome.status == AgentRunLog.Status.FAILED
    assert "Request payment" in err_outcome.reply_text
    assert Message.objects.filter(conversation=pilot_conv, kind=Message.Kind.PILOT).count() >= 2


@pytest.mark.django_db
def test_agent_pay_and_custom_reminder_commands_in_direct_dm(monkeypatch):
    group, _group_conv, riya, aman, _kabir = _setup_group()
    set_preferred_payment_method(member=aman, method=Membership.PreferredPaymentMethod.RAZORPAY_DEMO)
    expense = create_expense(
        group=group,
        payer=riya,
        title="Dinner",
        total_paise=40000,
        due_at=clock.now(group) + timedelta(hours=4),
        participant_ids=[aman.pk],
        split_mode="equal",
        include_payer=True,
    )
    share = ExpenseShare.objects.get(expense=expense, member=aman)
    dm = get_or_create_direct_conversation(user_a=riya.user, user_b=aman.user)

    fake_provider = _FakeProvider()
    monkeypatch.setattr("payments.services.get_payment_provider", lambda: fake_provider)

    pay_outcome = process_pilot_command(
        user=aman.user,
        conversation=dm,
        text="@pilot pay my dinner share",
    )
    assert pay_outcome.status == AgentRunLog.Status.ACTED
    share.refresh_from_db()
    assert share.razorpay_link_id.startswith("plink_")
    assert "razorpay" in pay_outcome.reply_text.lower()

    rem_outcome = process_pilot_command(
        user=aman.user,
        conversation=dm,
        text="@pilot remind me 35 minutes before deadline",
    )
    assert rem_outcome.status == AgentRunLog.Status.ACTED
    share.refresh_from_db()
    assert share.heads_up_minutes == 35


@pytest.mark.django_db
@override_settings(AGENT_HOURLY_LIMIT=2)
def test_agent_hourly_rate_limit(monkeypatch):
    group, group_conv, riya, _aman, _kabir = _setup_group()
    for i in range(2):
        res = process_pilot_command(
            user=riya.user,
            conversation=group_conv,
            text=f"@pilot hello {i}",
        )
        assert res.status != AgentRunLog.Status.RATE_LIMITED

    limited = process_pilot_command(
        user=riya.user,
        conversation=group_conv,
        text="@pilot one too many",
    )
    assert limited.status == AgentRunLog.Status.RATE_LIMITED


@pytest.mark.django_db
def test_voice_endpoints_hinglish_transcript_and_permissions(rf, client):
    group, group_conv, riya, aman, _kabir = _setup_group()
    outsider = User.objects.create_user(username="outsider_v", first_name="Out", password="pw")

    # Non-member cannot reach chat voice endpoint (404)
    client.force_login(outsider)
    assert client.post(reverse("agent:chat_voice_command", args=[group_conv.pk])).status_code == 404

    # Direct view call with FakeVoiceTranscriber (audio upload in Hinglish)
    audio = SimpleUploadedFile("clip.webm", b"fake-webm-audio", content_type="audio/webm")
    req = rf.post(
        reverse("agent:pilot_voice_command"),
        data={"audio": audio},
    )
    req.user = riya.user
    fake_stt = FakeVoiceTranscriber(
        transcript="Maine 600 diya dinner ke liye splitters Aman and Kabir deadline tomorrow 8pm"
    )
    resp = pilot_voice_command(req, transcriber=fake_stt)
    assert resp.status_code == 200
    import json

    body = json.loads(resp.content)
    assert body["ok"] is True
    assert body["status"] == AgentRunLog.Status.PROPOSED
    assert body["proposal_id"] is not None

    # Group voice command posts human text into group chat & triggers Pilot safely
    audio2 = SimpleUploadedFile("group.webm", b"fake-webm-2", content_type="audio/webm")
    req2 = rf.post(
        reverse("agent:chat_voice_command", args=[group_conv.pk]),
        data={"audio": audio2},
    )
    req2.user = aman.user
    resp2 = chat_voice_command(
        req2,
        conversation_id=group_conv.pk,
        transcriber=FakeVoiceTranscriber(transcript="Hey Pilot remind me 25 minutes before deadline"),
    )
    assert resp2.status_code == 200
    assert Message.objects.filter(conversation=group_conv, sender=aman.user, kind=Message.Kind.TEXT).exists()
