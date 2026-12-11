from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from pathlib import Path

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from chat.models import ActivityLog, Group, Membership, Message
from chat.services import (
    InvalidUpiId,
    get_or_create_direct_conversation,
    get_or_create_pilot_conversation,
    post_pilot_card,
)
from . import clock
from .models import Expense, ExpenseProposal, ExpenseProposalMember, ExpenseShare
from .notify import format_ist_deadline, send_initial_requests
from .services import (
    InvalidExpense,
    InvalidExpenseState,
    NotExpensePayer,
    NotShareDebtor,
    _content_file_from_field,
    _prepare_expense_data,
    build_upi_uri,
    create_expense,
)
from .splits import format_rupees


class NotProposalParticipant(ValueError):
    """Raised when someone outside the proposal participants tries to respond to consent."""


def _copy_latest_group_qr_for_payer(*, group: Group, payer: Membership) -> ContentFile | None:
    latest = (
        Expense.objects.filter(group=group, payer=payer)
        .exclude(qr_image="")
        .exclude(qr_image__isnull=True)
        .order_by("-created_at", "-pk")
        .first()
    )
    if latest is None or not latest.qr_image or not getattr(latest.qr_image, "name", ""):
        return None
    try:
        if not latest.qr_image.storage.exists(latest.qr_image.name):
            return None
        with latest.qr_image.open("rb") as handle:
            data = handle.read()
    except OSError:
        return None
    if not data:
        return None
    return ContentFile(data, name=Path(latest.qr_image.name).name or "qr.png")


@transaction.atomic
def create_expense_proposal(
    *,
    group: Group,
    payer: Membership,
    title: str,
    total_paise: int,
    due_at: datetime,
    participant_ids: Iterable[int],
    split_mode: str = "equal",
    include_payer: bool = True,
    payer_share_paise: int | None = None,
    custom_amounts: Mapping[int, int] | None = None,
    qr_file=None,
    heads_up_minutes: int = 10,
    source_message: Message | None = None,
    assumption_note: str = "",
    raw_prompt: str = "",
) -> ExpenseProposal:
    """Validate and stage an agent/voice expense proposal in the payer's Pilot thread without creating shares yet."""
    if isinstance(heads_up_minutes, bool) or not isinstance(heads_up_minutes, int) or not (0 <= heads_up_minutes <= 1440):
        raise InvalidExpense("Reminder lead time must be between 0 and 1440 minutes.")

    locked_group = Group.objects.select_for_update().get(pk=group.pk)
    try:
        locked_payer = Membership.objects.select_for_update().get(pk=payer.pk, group=locked_group)
    except Membership.DoesNotExist as exc:
        raise InvalidExpense("Payer must belong to this group.") from exc

    effective_qr = qr_file or _copy_latest_group_qr_for_payer(group=locked_group, payer=locked_payer)
    prepared = _prepare_expense_data(
        locked_group=locked_group,
        locked_payer=locked_payer,
        title=title,
        total_paise=total_paise,
        due_at=due_at,
        participant_ids=participant_ids,
        split_mode=split_mode,
        include_payer=include_payer,
        payer_share_paise=payer_share_paise,
        custom_amounts=custom_amounts,
        qr_file=effective_qr,
        require_qr=False,
    )

    proposal = ExpenseProposal(
        group=prepared.group,
        payer=prepared.payer,
        source_message=source_message,
        title=prepared.title,
        total_paise=prepared.total_paise,
        due_at=prepared.due_at_ist,
        heads_up_minutes=heads_up_minutes,
        split_mode=prepared.split_mode,
        include_payer=prepared.include_payer,
        qr_image=prepared.validated_qr.content_file if prepared.validated_qr else None,
        qr_sha256=prepared.validated_qr.sha256 if prepared.validated_qr else "",
        upi_uri=prepared.upi_uri,
        assumption_note=(assumption_note or "").strip()[:300],
        raw_prompt=(raw_prompt or "").strip()[:500],
        status=ExpenseProposal.Status.AWAITING_PAYER,
    )
    proposal.full_clean()
    proposal.save()

    for member in prepared.ordered_members:
        pm = ExpenseProposalMember(
            proposal=proposal,
            member=member,
            decision=ExpenseProposalMember.Decision.PENDING,
            custom_amount_paise=prepared.debtor_amounts[member.pk] if split_mode == "custom" else None,
        )
        pm.full_clean()
        pm.save()

    pilot_conv = get_or_create_pilot_conversation(user=locked_payer.user)
    due_label = format_ist_deadline(prepared.due_at_ist)
    card_text = (
        f"Prepared split proposal: {prepared.title} ({format_rupees(prepared.total_paise)}) in {locked_group.name}. "
        f"Due {due_label}. Confirm below to ask splitters or send payment requests."
    )[:500]
    post_pilot_card(
        conversation=pilot_conv,
        kind=Message.Kind.EXPENSE_CARD,
        text=card_text,
        payload={
            "event": "proposal_created",
            "proposal_id": proposal.pk,
            "group_id": locked_group.pk,
        },
        dedupe_key=f"proposal:{proposal.pk}:card",
    )

    ActivityLog.objects.create(
        group=locked_group,
        actor=locked_payer,
        action="expense_proposal_created",
        details={
            "proposal_id": proposal.pk,
            "title": proposal.title,
            "total_paise": proposal.total_paise,
            "participant_count": len(prepared.ordered_members),
            "heads_up_minutes": heads_up_minutes,
        },
    )
    return proposal


@transaction.atomic
def start_proposal_consent(
    *,
    proposal: ExpenseProposal,
    actor: Membership,
    response_minutes: int = 15,
    qr_file=None,
) -> ExpenseProposal:
    """Lock the proposal, store its response cutoff, and message each candidate splitter in DM for Yes/No."""
    if isinstance(response_minutes, bool) or not isinstance(response_minutes, int) or not (1 <= response_minutes <= 1440):
        raise InvalidExpense("Response window must be between 1 and 1440 minutes.")

    group_id = ExpenseProposal.objects.values_list("group_id", flat=True).get(pk=proposal.pk)
    locked_group = Group.objects.select_for_update().get(pk=group_id)
    try:
        locked_actor = Membership.objects.select_for_update().get(pk=actor.pk, group=locked_group)
    except Membership.DoesNotExist as exc:
        raise NotExpensePayer("Only the proposal creator can ask splitters.") from exc

    locked_proposal = (
        ExpenseProposal.objects.select_for_update()
        .select_related("group", "payer", "payer__user")
        .get(pk=proposal.pk, group=locked_group)
    )
    if locked_proposal.payer_id != locked_actor.pk:
        raise NotExpensePayer("Only the proposal creator can ask splitters.")
    if locked_proposal.status == ExpenseProposal.Status.COLLECTING_CONSENT:
        return locked_proposal
    if locked_proposal.status == ExpenseProposal.Status.CONFIRMED:
        return locked_proposal
    if locked_proposal.status != ExpenseProposal.Status.AWAITING_PAYER:
        raise InvalidExpenseState("This proposal was cancelled and cannot ask splitters.")

    if qr_file is not None:
        from .uploads import validate_and_inspect_qr

        validated_qr = validate_and_inspect_qr(qr_file)
        locked_proposal.qr_image = validated_qr.content_file
        locked_proposal.qr_sha256 = validated_qr.sha256
        if validated_qr.upi_uri:
            locked_proposal.upi_uri = validated_qr.upi_uri
        elif locked_actor.upi_id:
            locked_proposal.upi_uri = build_upi_uri(
                upi_id=locked_actor.upi_id,
                display_name=locked_actor.display_name,
            )

    current_now = clock.now(locked_group)
    if locked_proposal.due_at <= current_now:
        raise InvalidExpenseState("Expense deadline is already in the past.")

    cutoff = current_now + timedelta(minutes=response_minutes)
    if cutoff > locked_proposal.due_at:
        cutoff = locked_proposal.due_at

    locked_proposal.status = ExpenseProposal.Status.COLLECTING_CONSENT
    locked_proposal.response_deadline_at = cutoff
    locked_proposal.full_clean()
    locked_proposal.save()

    participants = list(
        ExpenseProposalMember.objects.select_for_update()
        .filter(proposal=locked_proposal)
        .select_related("member", "member__user")
        .order_by("pk")
    )
    cutoff_label = format_ist_deadline(cutoff)
    for pm in participants:
        if pm.member.user_id == locked_proposal.payer.user_id:
            continue
        dm = get_or_create_direct_conversation(
            user_a=locked_proposal.payer.user,
            user_b=pm.member.user,
        )
        ask_text = (
            f"{locked_proposal.payer.display_name} asks: were you included in "
            f"'{locked_proposal.title}' ({format_rupees(locked_proposal.total_paise)})? "
            f"Reply Yes or No by {cutoff_label} (no reply includes you automatically)."
        )[:500]
        post_pilot_card(
            conversation=dm,
            kind=Message.Kind.CONSENT_REQUEST,
            text=ask_text,
            payload={
                "event": "consent_request",
                "proposal_id": locked_proposal.pk,
                "proposal_member_id": pm.pk,
                "group_id": locked_group.pk,
            },
            dedupe_key=f"consent:{locked_proposal.pk}:{pm.pk}",
        )

    ActivityLog.objects.create(
        group=locked_group,
        actor=locked_actor,
        action="proposal_consent_started",
        details={
            "proposal_id": locked_proposal.pk,
            "response_deadline_at": cutoff.isoformat(),
            "participant_count": len(participants),
        },
    )
    return locked_proposal


def _finalize_proposal_locked(
    *,
    locked_group: Group,
    locked_payer: Membership,
    locked_proposal: ExpenseProposal,
    direct_confirm: bool = False,
    qr_file=None,
) -> Expense | None:
    if locked_proposal.status == ExpenseProposal.Status.CONFIRMED and locked_proposal.created_expense_id:
        existing_expense = Expense.objects.get(pk=locked_proposal.created_expense_id)
        send_initial_requests(existing_expense)
        return existing_expense
    if locked_proposal.status == ExpenseProposal.Status.CANCELLED:
        return None

    participants = list(
        ExpenseProposalMember.objects.select_for_update()
        .filter(proposal=locked_proposal)
        .select_related("member", "member__user")
        .order_by("pk")
    )
    if direct_confirm:
        included = [pm for pm in participants]
    else:
        # User rule: non-responders ('pending') at cutoff are INCLUDED automatically; only 'no' is excluded.
        included = [pm for pm in participants if pm.decision != ExpenseProposalMember.Decision.NO]

    if not included:
        locked_proposal.status = ExpenseProposal.Status.CANCELLED
        locked_proposal.full_clean()
        locked_proposal.save(update_fields=["status"])

        pilot_conv = get_or_create_pilot_conversation(user=locked_payer.user)
        post_pilot_card(
            conversation=pilot_conv,
            kind=Message.Kind.PILOT,
            text=(
                f"Everyone opted out of {locked_proposal.title} ({locked_group.name}), "
                f"so no payment request was sent."
            )[:500],
            payload={
                "event": "proposal_no_debtors",
                "proposal_id": locked_proposal.pk,
                "group_id": locked_group.pk,
            },
            dedupe_key=f"proposal:{locked_proposal.pk}:no_debtors",
        )
        ActivityLog.objects.create(
            group=locked_group,
            actor=locked_payer,
            action="expense_proposal_cancelled",
            details={"proposal_id": locked_proposal.pk, "reason": "no_debtors"},
        )
        return None

    effective_qr = qr_file
    if effective_qr is None and locked_proposal.qr_image and getattr(locked_proposal.qr_image, "name", ""):
        effective_qr = _content_file_from_field(locked_proposal.qr_image)
    if effective_qr is None:
        effective_qr = _copy_latest_group_qr_for_payer(group=locked_group, payer=locked_payer)

    due_at = locked_proposal.due_at
    current_now = clock.now(locked_group)
    if due_at <= current_now:
        # Ensure late auto-finalizations right at response_deadline == due_at still create an overdue expense cleanly.
        due_at = current_now + timedelta(minutes=1)

    included_ids = [pm.member_id for pm in included]
    custom_amounts = None
    split_mode = locked_proposal.split_mode
    if split_mode == "custom" and len(included) == len(participants) and all(
        pm.custom_amount_paise is not None for pm in included
    ):
        custom_amounts = {pm.member_id: int(pm.custom_amount_paise) for pm in included}
    else:
        split_mode = "equal"

    expense = create_expense(
        group=locked_group,
        payer=locked_payer,
        title=locked_proposal.title,
        total_paise=locked_proposal.total_paise,
        due_at=due_at,
        participant_ids=included_ids,
        split_mode=split_mode,
        include_payer=locked_proposal.include_payer,
        custom_amounts=custom_amounts,
        qr_file=effective_qr,
        request_id=locked_proposal.request_id,
        require_qr=False,
        heads_up_minutes=locked_proposal.heads_up_minutes,
    )

    locked_proposal.status = ExpenseProposal.Status.CONFIRMED
    locked_proposal.created_expense = expense
    locked_proposal.confirmed_at = timezone.now()
    locked_proposal.full_clean()
    locked_proposal.save(update_fields=["status", "created_expense", "confirmed_at"])
    return expense


@transaction.atomic
def respond_to_proposal(*, proposal_id: int, actor: Membership, decision: str) -> ExpenseProposal:
    """Record a debtor's Yes/No consent response and auto-finalize if all splitters have replied."""
    if decision not in {ExpenseProposalMember.Decision.YES, ExpenseProposalMember.Decision.NO}:
        raise InvalidExpense("Choose Yes or No.")

    group_id = ExpenseProposal.objects.values_list("group_id", flat=True).get(pk=proposal_id)
    locked_group = Group.objects.select_for_update().get(pk=group_id)
    try:
        locked_actor = Membership.objects.select_for_update().get(pk=actor.pk, group=locked_group)
    except Membership.DoesNotExist as exc:
        raise NotProposalParticipant("You are not a participant on this split proposal.") from exc

    locked_proposal = (
        ExpenseProposal.objects.select_for_update()
        .select_related("group", "payer", "payer__user")
        .get(pk=proposal_id, group=locked_group)
    )
    if locked_proposal.status != ExpenseProposal.Status.COLLECTING_CONSENT:
        raise InvalidExpenseState("This split check is no longer accepting responses.")

    participants = list(
        ExpenseProposalMember.objects.select_for_update()
        .filter(proposal=locked_proposal)
        .select_related("member", "member__user")
        .order_by("pk")
    )
    target_pm = next((pm for pm in participants if pm.member_id == locked_actor.pk), None)
    if target_pm is None:
        raise NotProposalParticipant("You are not listed on this split proposal.")

    if target_pm.decision != decision:
        target_pm.decision = decision
        target_pm.responded_at = clock.now(locked_group)
        target_pm.full_clean()
        target_pm.save(update_fields=["decision", "responded_at"])
        ActivityLog.objects.create(
            group=locked_group,
            actor=locked_actor,
            action="proposal_member_responded",
            details={
                "proposal_id": locked_proposal.pk,
                "decision": decision,
            },
        )

    if all(pm.decision != ExpenseProposalMember.Decision.PENDING for pm in participants):
        locked_payer = Membership.objects.select_for_update().get(pk=locked_proposal.payer_id)
        _finalize_proposal_locked(
            locked_group=locked_group,
            locked_payer=locked_payer,
            locked_proposal=locked_proposal,
            direct_confirm=False,
        )
    return locked_proposal


@transaction.atomic
def finalize_proposal(
    *,
    proposal: ExpenseProposal,
    actor: Membership | None = None,
    direct_confirm: bool = False,
    qr_file=None,
) -> Expense | None:
    """Confirm and finalize a proposal into a persisted Expense (idempotent)."""
    group_id = ExpenseProposal.objects.values_list("group_id", flat=True).get(pk=proposal.pk)
    locked_group = Group.objects.select_for_update().get(pk=group_id)
    locked_proposal = (
        ExpenseProposal.objects.select_for_update()
        .select_related("group", "payer", "payer__user")
        .get(pk=proposal.pk, group=locked_group)
    )
    locked_payer = Membership.objects.select_for_update().get(pk=locked_proposal.payer_id)
    if actor is not None and (actor.group_id != locked_group.pk or actor.pk != locked_payer.pk):
        raise NotExpensePayer("Only the proposal creator can confirm this expense.")

    if locked_proposal.status == ExpenseProposal.Status.CANCELLED:
        raise InvalidExpenseState("This proposal was cancelled.")

    return _finalize_proposal_locked(
        locked_group=locked_group,
        locked_payer=locked_payer,
        locked_proposal=locked_proposal,
        direct_confirm=direct_confirm,
        qr_file=qr_file,
    )


@transaction.atomic
def cancel_proposal(*, proposal: ExpenseProposal, actor: Membership) -> ExpenseProposal:
    """Cancel an unconfirmed or consent-stage proposal before any shares are created."""
    group_id = ExpenseProposal.objects.values_list("group_id", flat=True).get(pk=proposal.pk)
    locked_group = Group.objects.select_for_update().get(pk=group_id)
    locked_proposal = (
        ExpenseProposal.objects.select_for_update()
        .select_related("group", "payer")
        .get(pk=proposal.pk, group=locked_group)
    )
    if actor.group_id != locked_group.pk or actor.pk != locked_proposal.payer_id:
        raise NotExpensePayer("Only the proposal creator can cancel this proposal.")
    if locked_proposal.status == ExpenseProposal.Status.CONFIRMED:
        raise InvalidExpenseState("Confirmed proposals already created an expense.")
    if locked_proposal.status == ExpenseProposal.Status.CANCELLED:
        return locked_proposal

    locked_proposal.status = ExpenseProposal.Status.CANCELLED
    locked_proposal.full_clean()
    locked_proposal.save(update_fields=["status"])
    ActivityLog.objects.create(
        group=locked_group,
        actor=locked_proposal.payer,
        action="expense_proposal_cancelled",
        details={"proposal_id": locked_proposal.pk, "reason": "payer_cancelled"},
    )
    return locked_proposal


def finalize_due_proposals(*, group: Group | None = None) -> int:
    """Finalize any consent-stage proposals whose response_deadline_at <= group now."""
    qs = ExpenseProposal.objects.filter(
        status=ExpenseProposal.Status.COLLECTING_CONSENT,
        response_deadline_at__isnull=False,
    ).select_related("group")
    if group is not None:
        qs = qs.filter(group=group)

    finalized = 0
    for proposal in qs.order_by("pk"):
        if clock.now(proposal.group) >= proposal.response_deadline_at:
            finalize_proposal(proposal=proposal)
            finalized += 1
    return finalized


@transaction.atomic
def set_preferred_payment_method(*, member: Membership, method: str) -> Membership:
    """Persist a member's preferred payment method inside one group."""
    allowed = {
        Membership.PreferredPaymentMethod.NONE,
        Membership.PreferredPaymentMethod.RAZORPAY_DEMO,
        Membership.PreferredPaymentMethod.UPI_APP,
        Membership.PreferredPaymentMethod.SCREENSHOT,
    }
    if method not in allowed:
        raise InvalidUpiId("Choose a valid payment preference.")

    locked_member = Membership.objects.select_for_update().select_related("group").get(pk=member.pk)
    if locked_member.preferred_payment_method == method:
        return locked_member
    locked_member.preferred_payment_method = method
    locked_member.full_clean()
    locked_member.save(update_fields=["preferred_payment_method"])
    ActivityLog.objects.create(
        group=locked_member.group,
        actor=locked_member,
        action="member_payment_method_updated",
        details={"method": method},
    )
    return locked_member


@transaction.atomic
def set_reminder_lead_time(
    *,
    actor: Membership,
    minutes_before: int,
    expense_id: int | None = None,
    share_id: int | None = None,
) -> tuple[Expense | ExpenseShare, int]:
    """Update the heads-up reminder lead time for an expense (payer) or individual share (debtor)."""
    if isinstance(minutes_before, bool) or not isinstance(minutes_before, int) or not (1 <= minutes_before <= 1440):
        raise InvalidExpense("Reminder lead time must be between 1 and 1440 minutes before the deadline.")

    if share_id is not None:
        try:
            group_id, target_expense_id = ExpenseShare.objects.values_list(
                "expense__group_id", "expense_id"
            ).get(pk=share_id)
        except ExpenseShare.DoesNotExist as exc:
            raise InvalidExpense("Share not found.") from exc
        locked_group = Group.objects.select_for_update().get(pk=group_id)
        locked_expense = Expense.objects.select_for_update().get(pk=target_expense_id, group=locked_group)
        locked_share = ExpenseShare.objects.select_for_update().get(pk=share_id, expense=locked_expense)
        if locked_share.member_id != actor.pk:
            raise NotShareDebtor("Only the share debtor can change their reminder lead time.")
        if locked_expense.status != Expense.Status.OPEN or locked_share.status != ExpenseShare.Status.PENDING:
            raise InvalidExpenseState("Cannot adjust reminder lead time for a settled or closed share.")
        locked_share.heads_up_minutes = minutes_before
        locked_share.full_clean()
        locked_share.save(update_fields=["heads_up_minutes"])
        ActivityLog.objects.create(
            group=locked_group,
            actor=actor,
            action="share_reminder_lead_updated",
            details={"share_id": locked_share.pk, "minutes_before": minutes_before},
        )
        return locked_share, minutes_before

    if expense_id is not None:
        group_id = Expense.objects.values_list("group_id", flat=True).get(pk=expense_id)
        locked_group = Group.objects.select_for_update().get(pk=group_id)
        locked_expense = Expense.objects.select_for_update().get(pk=expense_id, group=locked_group)
        if locked_expense.payer_id != actor.pk:
            raise NotExpensePayer("Only the expense payer can change the group expense reminder timing.")
        if locked_expense.status != Expense.Status.OPEN:
            raise InvalidExpenseState("Cannot adjust reminder timing for a closed or cancelled expense.")
        locked_expense.heads_up_minutes = minutes_before
        locked_expense.full_clean()
        locked_expense.save(update_fields=["heads_up_minutes"])
        ActivityLog.objects.create(
            group=locked_group,
            actor=actor,
            action="expense_reminder_lead_updated",
            details={"expense_id": locked_expense.pk, "minutes_before": minutes_before},
        )
        return locked_expense, minutes_before

    raise InvalidExpense("Specify an expense or share to update reminder timing.")
