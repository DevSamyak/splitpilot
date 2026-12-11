from dataclasses import dataclass
import uuid

from django.conf import settings
from django.db.models import Count, Prefetch, Q, QuerySet
from django.shortcuts import get_object_or_404
from django.urls import reverse

from accounts.models import User
from chat.models import Conversation, Group, Membership, Message
from .clock import now as group_now
from .models import (
    Expense,
    ExpenseDraft,
    ExpenseProposal,
    ExpenseProposalMember,
    ExpenseShare,
    PaymentProof,
)
from .splits import equal_split, extract_payer_upi_id, upi_link


@dataclass(frozen=True)
class ShareRowView:
    share: ExpenseShare
    is_overdue: bool
    display_status: str
    display_label: str
    is_mine: bool
    upi_pay_url: str = ""


@dataclass(frozen=True)
class ExpenseCardView:
    expense: Expense
    share_rows: list[ShareRowView]
    collected_paise: int
    collectable_paise: int
    paid_count: int
    active_count: int
    progress_percent: int
    has_overdue: bool
    is_payer: bool


@dataclass(frozen=True)
class DashboardSummary:
    cards: list[ExpenseCardView]
    open_count: int
    pending_paise: int
    collected_paise: int
    overdue_count: int
    my_pending_paise: int


@dataclass(frozen=True)
class DraftParticipantShareView:
    member: Membership
    amount_paise: int


@dataclass(frozen=True)
class DraftPreviewView:
    draft: ExpenseDraft
    shares: list[DraftParticipantShareView]
    has_qr: bool


@dataclass(frozen=True)
class DirectPaymentCard:
    share: ExpenseShare
    expense: Expense
    is_payer: bool
    is_debtor: bool
    is_overdue: bool
    display_status: str
    display_label: str
    has_qr: bool
    qr_url: str
    can_pay: bool
    can_check_payment: bool
    current_now: object
    payer_upi_id: str
    step_index: int
    paid_via_label: str
    expenses_url: str
    upi_pay_url: str = ""
    can_upload_proof: bool = False
    proof_attempts_used: int = 0
    proof_attempts_max: int = 5
    can_remind: bool = False
    remind_url: str = ""
    is_simulated: bool = False
    reminder_kind: str = ""


@dataclass(frozen=True)
class DirectProofCard:
    proof: PaymentProof
    share: ExpenseShare
    expense: Expense
    is_payer: bool
    is_debtor: bool
    can_review: bool
    image_url: str
    verdict: str
    verdict_label: str
    reasons: list[str]
    expenses_url: str
    confirm_url: str
    reject_url: str


@dataclass(frozen=True)
class DirectProofResultCard:
    share: ExpenseShare
    expense: Expense
    outcome: str
    is_payer: bool
    is_debtor: bool
    display_label: str
    expenses_url: str
    reason: str = ""


@dataclass(frozen=True)
class PilotNoteCard:
    expense: Expense | None
    share: ExpenseShare | None
    category: str
    is_all_settled: bool
    expenses_url: str
    direct_chat_url: str


@dataclass(frozen=True)
class DirectConsentCard:
    proposal: ExpenseProposal
    participant: ExpenseProposalMember
    is_payer: bool
    is_debtor: bool
    can_respond: bool
    decision: str
    decision_label: str
    proposal_status: str
    estimated_share_paise: int
    current_now: object
    respond_url: str
    expenses_url: str


@dataclass(frozen=True)
class PilotProposalCard:
    proposal: ExpenseProposal
    participants: list[ExpenseProposalMember]
    estimated_share_paise: int
    yes_count: int
    no_count: int
    pending_count: int
    can_confirm: bool
    can_finalize: bool
    can_cancel: bool
    has_qr: bool
    current_now: object
    ask_url: str
    confirm_url: str
    finalize_url: str
    cancel_url: str
    expenses_url: str


@dataclass(frozen=True)
class PilotOpenRequestSummary:
    expense: Expense
    collected_paise: int
    collectable_paise: int
    paid_count: int
    active_count: int
    progress_percent: int
    has_overdue: bool


@dataclass(frozen=True)
class PilotSummary:
    owed_to_you_paise: int
    owed_to_you_count: int
    you_owe_paise: int
    you_owe_count: int
    open_requests: list[PilotOpenRequestSummary]


def image_field_exists(image_field) -> bool:
    if not image_field or not getattr(image_field, "name", ""):
        return False
    try:
        return bool(image_field.storage.exists(image_field.name))
    except OSError:
        return False


def expenses_for_group(group: Group) -> QuerySet[Expense]:
    return (
        Expense.objects.filter(group=group)
        .select_related("payer")
        .prefetch_related(
            Prefetch(
                "shares",
                queryset=ExpenseShare.objects.select_related("member").order_by("pk"),
            )
        )
        .order_by("-created_at", "-pk")
    )


def get_expense_for_group_or_404(group: Group, expense_id: int) -> Expense:
    return get_object_or_404(
        Expense.objects.select_related("group", "payer"),
        pk=expense_id,
        group=group,
    )


def get_payer_draft_or_404(group: Group, payer: Membership, request_id: uuid.UUID) -> ExpenseDraft:
    return get_object_or_404(
        ExpenseDraft.objects.select_related("group", "payer"),
        group=group,
        payer=payer,
        request_id=request_id,
    )


def build_draft_preview(draft: ExpenseDraft) -> DraftPreviewView:
    ordered_ids = [int(item["member_id"]) for item in draft.participant_shares]
    members_by_id = {
        m.pk: m
        for m in Membership.objects.filter(group_id=draft.group_id, pk__in=ordered_ids)
    }
    share_views = [
        DraftParticipantShareView(
            member=members_by_id[int(item["member_id"])],
            amount_paise=int(item["amount_paise"]),
        )
        for item in draft.participant_shares
        if int(item["member_id"]) in members_by_id
    ]
    return DraftPreviewView(
        draft=draft,
        shares=share_views,
        has_qr=image_field_exists(draft.qr_image),
    )


def _share_status_presentation(share: ExpenseShare, current_now) -> tuple[bool, str, str]:
    overdue = share.is_overdue(current_now)
    if overdue:
        return True, "overdue", "Overdue"
    if share.expense.status == Expense.Status.CANCELLED and share.status != ExpenseShare.Status.PAID:
        return False, "cancelled", "Cancelled"
    return False, share.status, share.get_status_display()


def build_dashboard_summary(group: Group, viewer: Membership) -> DashboardSummary:
    current_now = group_now(group)
    cards: list[ExpenseCardView] = []
    open_count = 0
    total_pending_paise = 0
    total_collected_paise = 0
    overdue_count = 0
    my_pending_paise = 0

    for expense in expenses_for_group(group):
        share_rows: list[ShareRowView] = []
        collected_paise = 0
        collectable_paise = 0
        paid_count = 0
        active_count = 0
        has_overdue = False

        if expense.status == Expense.Status.OPEN:
            open_count += 1

        for share in expense.shares.all():
            overdue = share.is_overdue(current_now)
            if overdue:
                has_overdue = True
                overdue_count += 1
                display_status = "overdue"
                display_label = "Overdue"
            else:
                display_status = share.status
                display_label = share.get_status_display()

            if share.status != ExpenseShare.Status.WAIVED:
                active_count += 1
                collectable_paise += share.amount_paise

            if share.status == ExpenseShare.Status.PAID:
                paid_count += 1
                collected_paise += share.amount_paise
                if expense.status != Expense.Status.CANCELLED:
                    total_collected_paise += share.amount_paise
            elif share.status in {ExpenseShare.Status.PENDING, ExpenseShare.Status.AWAITING_REVIEW}:
                if expense.status == Expense.Status.OPEN:
                    total_pending_paise += share.amount_paise
                    if share.member_id == viewer.pk:
                        my_pending_paise += share.amount_paise

            is_mine = share.member_id == viewer.pk
            can_pay_row = (
                is_mine
                and expense.status == Expense.Status.OPEN
                and share.status == ExpenseShare.Status.PENDING
            )
            if can_pay_row:
                share.expense = expense
                row_upi_url = upi_link(share)
            else:
                row_upi_url = ""

            share_rows.append(
                ShareRowView(
                    share=share,
                    is_overdue=overdue,
                    display_status=display_status,
                    display_label=display_label,
                    is_mine=is_mine,
                    upi_pay_url=row_upi_url,
                )
            )

        progress_percent = round((collected_paise * 100) / collectable_paise) if collectable_paise else 0
        cards.append(
            ExpenseCardView(
                expense=expense,
                share_rows=share_rows,
                collected_paise=collected_paise,
                collectable_paise=collectable_paise,
                paid_count=paid_count,
                active_count=active_count,
                progress_percent=progress_percent,
                has_overdue=has_overdue,
                is_payer=(expense.payer_id == viewer.pk),
            )
        )

    return DashboardSummary(
        cards=cards,
        open_count=open_count,
        pending_paise=total_pending_paise,
        collected_paise=total_collected_paise,
        overdue_count=overdue_count,
        my_pending_paise=my_pending_paise,
    )


def attach_conversation_cards(
    *,
    viewer: User,
    conversation: Conversation,
    messages: list[Message],
) -> list[Message]:
    """Resolve viewer-relative cards from live persisted ExpenseShare rows without trusting payload state."""
    share_ids: list[int] = []
    proof_ids: list[int] = []
    proposal_ids: list[int] = []
    card_kinds = {
        Message.Kind.PAYMENT_REQUEST,
        Message.Kind.REMINDER,
        Message.Kind.PROOF,
        Message.Kind.PROOF_RESULT,
    }
    for msg in messages:
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        if msg.kind == Message.Kind.CONSENT_REQUEST:
            pid = payload.get("proposal_id")
            if isinstance(pid, int) and not isinstance(pid, bool):
                proposal_ids.append(pid)
        elif msg.kind in card_kinds:
            share_id = payload.get("share_id")
            if isinstance(share_id, int) and not isinstance(share_id, bool):
                share_ids.append(share_id)
            proof_id = payload.get("proof_id")
            if isinstance(proof_id, int) and not isinstance(proof_id, bool):
                proof_ids.append(proof_id)

    proposals_by_id = (
        {
            p.pk: p
            for p in ExpenseProposal.objects.filter(pk__in=proposal_ids)
            .filter(Q(payer__user=viewer) | Q(participants__member__user=viewer))
            .select_related("group", "payer", "payer__user")
            .prefetch_related(
                Prefetch(
                    "participants",
                    queryset=ExpenseProposalMember.objects.select_related("member", "member__user").order_by("pk"),
                )
            )
            .distinct()
        }
        if proposal_ids
        else {}
    )

    shares_by_id = (
        {
            s.pk: s
            for s in ExpenseShare.objects.filter(pk__in=share_ids)
            .filter(Q(member__user=viewer) | Q(expense__payer__user=viewer))
            .select_related(
                "expense",
                "expense__group",
                "expense__payer",
                "expense__payer__user",
                "member",
                "member__user",
            )
        }
        if share_ids
        else {}
    )
    proofs_by_id = (
        {
            p.pk: p
            for p in PaymentProof.objects.filter(pk__in=proof_ids)
            .filter(Q(share__member__user=viewer) | Q(share__expense__payer__user=viewer))
            .select_related("reviewed_by")
        }
        if proof_ids
        else {}
    )
    proof_attempts_by_share = (
        {
            row["share_id"]: row["cnt"]
            for row in PaymentProof.objects.filter(share_id__in=share_ids)
            .values("share_id")
            .annotate(cnt=Count("pk"))
        }
        if share_ids
        else {}
    )

    now_by_group: dict[int, object] = {}

    def _now_for_group(group: Group):
        if group.pk not in now_by_group:
            now_by_group[group.pk] = group_now(group)
        return now_by_group[group.pk]

    for msg in messages:
        msg.payment_card = None
        msg.proof_card = None
        msg.proof_result_card = None
        msg.pilot_note_card = None
        msg.consent_card = None
        msg.proposal_card = None
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        if msg.kind == Message.Kind.CONSENT_REQUEST:
            pid = payload.get("proposal_id")
            pm_id = payload.get("proposal_member_id")
            proposal = proposals_by_id.get(pid) if isinstance(pid, int) and not isinstance(pid, bool) else None
            if proposal is not None:
                participants = list(proposal.participants.all())
                target_pm = next(
                    (pm for pm in participants if pm.pk == pm_id),
                    next((pm for pm in participants if pm.member.user_id == viewer.pk), None),
                )
                if target_pm is not None:
                    active_count = len([pm for pm in participants if pm.decision != ExpenseProposalMember.Decision.NO])
                    total_count = max(active_count + (1 if proposal.include_payer else 0), 1)
                    est_paise = equal_split(proposal.total_paise, total_count)[0]
                    is_payer_view = proposal.payer.user_id == viewer.pk
                    is_debtor_view = target_pm.member.user_id == viewer.pk
                    can_resp = (
                        is_debtor_view
                        and proposal.status == ExpenseProposal.Status.COLLECTING_CONSENT
                    )
                    msg.consent_card = DirectConsentCard(
                        proposal=proposal,
                        participant=target_pm,
                        is_payer=is_payer_view,
                        is_debtor=is_debtor_view,
                        can_respond=can_resp,
                        decision=target_pm.decision,
                        decision_label=target_pm.get_decision_display(),
                        proposal_status=proposal.status,
                        estimated_share_paise=est_paise,
                        current_now=_now_for_group(proposal.group),
                        respond_url=reverse(
                            "expenses:proposal_respond",
                            args=[proposal.group_id, proposal.pk],
                        ),
                        expenses_url=reverse("expenses:dashboard", args=[proposal.group_id]),
                    )
            continue
        share_id = payload.get("share_id")
        if not isinstance(share_id, int) or isinstance(share_id, bool):
            continue
        share = shares_by_id.get(share_id)
        if share is None:
            continue

        is_debtor = share.member.user_id == viewer.pk
        is_payer = share.expense.payer.user_id == viewer.pk

        if msg.kind in {Message.Kind.PAYMENT_REQUEST, Message.Kind.REMINDER}:
            current_now = _now_for_group(share.expense.group)
            overdue, display_status, display_label = _share_status_presentation(share, current_now)
            can_pay = (
                is_debtor
                and share.expense.status == Expense.Status.OPEN
                and share.status == ExpenseShare.Status.PENDING
            )
            can_check = (
                (is_debtor or is_payer)
                and share.expense.group.payment_mode == Group.PaymentMode.DEMO
                and share.expense.status == Expense.Status.OPEN
                and share.status in {ExpenseShare.Status.PENDING, ExpenseShare.Status.AWAITING_REVIEW}
                and bool(share.razorpay_link_id)
            )
            has_msg_qr = image_field_exists(msg.attachment)
            has_expense_qr = image_field_exists(share.expense.qr_image)
            qr_url = ""
            if has_msg_qr:
                qr_url = reverse("chat:chat_attachment", args=[conversation.pk, msg.pk])
            elif has_expense_qr:
                qr_url = reverse("expenses:expense_qr", args=[share.expense.group_id, share.expense_id])

            if share.status == ExpenseShare.Status.PAID:
                step_index = 3
            elif share.status == ExpenseShare.Status.AWAITING_REVIEW:
                step_index = 2
            else:
                step_index = 1

            attempts_used = proof_attempts_by_share.get(share.pk, 0)
            can_remind = (
                is_payer
                and share.expense.status == Expense.Status.OPEN
                and share.status == ExpenseShare.Status.PENDING
            )
            msg.payment_card = DirectPaymentCard(
                share=share,
                expense=share.expense,
                is_payer=is_payer,
                is_debtor=is_debtor,
                is_overdue=overdue,
                display_status=display_status,
                display_label=display_label,
                has_qr=has_msg_qr or has_expense_qr,
                qr_url=qr_url,
                can_pay=can_pay,
                can_check_payment=can_check,
                current_now=current_now,
                payer_upi_id=extract_payer_upi_id(share.expense),
                step_index=step_index,
                paid_via_label=share.get_paid_via_display() if share.paid_via else "",
                expenses_url=reverse("expenses:dashboard", args=[share.expense.group_id]),
                upi_pay_url=upi_link(share) if can_pay else "",
                can_upload_proof=can_pay and attempts_used < settings.PROOF_MAX_ATTEMPTS,
                proof_attempts_used=attempts_used,
                proof_attempts_max=settings.PROOF_MAX_ATTEMPTS,
                can_remind=can_remind,
                remind_url=(
                    reverse("expenses:share_remind", args=[share.expense.group_id, share.pk])
                    if can_remind
                    else ""
                ),
                is_simulated=bool(payload.get("simulated")),
                reminder_kind=str(payload.get("reminder_kind") or ""),
            )
        elif msg.kind == Message.Kind.PROOF:
            raw_pid = payload.get("proof_id")
            proof = (
                proofs_by_id.get(raw_pid)
                if isinstance(raw_pid, int) and not isinstance(raw_pid, bool)
                else None
            )
            if proof is not None and proof.share_id == share.pk:
                can_review = (
                    is_payer
                    and share.expense.status == Expense.Status.OPEN
                    and share.status == ExpenseShare.Status.AWAITING_REVIEW
                    and proof.verdict == PaymentProof.Verdict.AWAITING_REVIEW
                )
                proof_url = (
                    reverse("expenses:proof_image", args=[share.expense.group_id, proof.pk])
                    if image_field_exists(proof.image)
                    else ""
                )
                msg.proof_card = DirectProofCard(
                    proof=proof,
                    share=share,
                    expense=share.expense,
                    is_payer=is_payer,
                    is_debtor=is_debtor,
                    can_review=can_review,
                    image_url=proof_url,
                    verdict=proof.verdict,
                    verdict_label=proof.get_verdict_display(),
                    reasons=list(proof.reasons) if isinstance(proof.reasons, list) else [],
                    expenses_url=reverse("expenses:dashboard", args=[share.expense.group_id]),
                    confirm_url=reverse("expenses:proof_confirm", args=[share.expense.group_id, proof.pk]),
                    reject_url=reverse("expenses:proof_reject", args=[share.expense.group_id, proof.pk]),
                )
        elif msg.kind == Message.Kind.PROOF_RESULT:
            raw_pid = payload.get("proof_id")
            proof = (
                proofs_by_id.get(raw_pid)
                if isinstance(raw_pid, int) and not isinstance(raw_pid, bool)
                else None
            )
            outcome = (
                "razorpay"
                if share.paid_via == ExpenseShare.PaidVia.RAZORPAY
                else str(payload.get("outcome") or "confirmed")
            )
            if outcome == "rejected":
                display_label = "Rejected"
                reason = str(
                    payload.get("reason")
                    or (proof.reasons[0] if proof is not None and proof.reasons else "")
                )
            else:
                display_label = share.get_status_display()
                reason = ""
            msg.proof_result_card = DirectProofResultCard(
                share=share,
                expense=share.expense,
                outcome=outcome,
                is_payer=is_payer,
                is_debtor=is_debtor,
                display_label=display_label,
                expenses_url=reverse("expenses:dashboard", args=[share.expense.group_id]),
                reason=reason,
            )
    return messages


def attach_pilot_cards(*, viewer: User, messages: list[Message]) -> list[Message]:
    """Enrich Pilot thread messages from live DB Expense/ExpenseShare records."""
    expense_ids: set[int] = set()
    share_ids: set[int] = set()
    proposal_ids: set[int] = set()
    for msg in messages:
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        eid = payload.get("expense_id")
        sid = payload.get("share_id")
        pid = payload.get("proposal_id")
        if isinstance(eid, int) and not isinstance(eid, bool):
            expense_ids.add(eid)
        if isinstance(sid, int) and not isinstance(sid, bool):
            share_ids.add(sid)
        if isinstance(pid, int) and not isinstance(pid, bool):
            proposal_ids.add(pid)

    proposals_by_id = (
        {
            p.pk: p
            for p in ExpenseProposal.objects.filter(pk__in=proposal_ids, payer__user=viewer)
            .select_related("group", "payer", "created_expense")
            .prefetch_related(
                Prefetch(
                    "participants",
                    queryset=ExpenseProposalMember.objects.select_related("member").order_by("pk"),
                )
            )
        }
        if proposal_ids
        else {}
    )

    shares_by_id = (
        {
            s.pk: s
            for s in ExpenseShare.objects.filter(pk__in=share_ids)
            .filter(Q(member__user=viewer) | Q(expense__payer__user=viewer))
            .select_related("expense", "expense__group", "expense__payer", "member")
        }
        if share_ids
        else {}
    )
    expenses_by_id = (
        {
            e.pk: e
            for e in Expense.objects.filter(pk__in=expense_ids)
            .filter(Q(payer__user=viewer) | Q(shares__member__user=viewer))
            .select_related("group", "payer")
            .distinct()
        }
        if expense_ids
        else {}
    )

    peer_keys: dict[int, str] = {}
    for share in shares_by_id.values():
        other_uid = (
            share.member.user_id
            if share.expense.payer.user_id == viewer.pk
            else share.expense.payer.user_id
        )
        if other_uid and other_uid != viewer.pk:
            low, high = sorted((viewer.pk, other_uid))
            peer_keys[other_uid] = f"{low}:{high}"
    conv_by_key = (
        {
            c.direct_key: c.pk
            for c in Conversation.objects.filter(
                kind=Conversation.Kind.DIRECT,
                direct_key__in=list(peer_keys.values()),
            ).only("pk", "direct_key")
        }
        if peer_keys
        else {}
    )

    for msg in messages:
        msg.payment_card = None
        msg.proof_card = None
        msg.proof_result_card = None
        msg.consent_card = None
        msg.proposal_card = None
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        pid = payload.get("proposal_id")
        if msg.kind == Message.Kind.EXPENSE_CARD and isinstance(pid, int) and not isinstance(pid, bool):
            proposal = proposals_by_id.get(pid)
            if proposal is not None:
                participants = list(proposal.participants.all())
                yes_count = sum(1 for pm in participants if pm.decision == ExpenseProposalMember.Decision.YES)
                no_count = sum(1 for pm in participants if pm.decision == ExpenseProposalMember.Decision.NO)
                pending_count = sum(1 for pm in participants if pm.decision == ExpenseProposalMember.Decision.PENDING)
                included_count = yes_count + pending_count + (1 if proposal.include_payer else 0)
                est_paise = equal_split(proposal.total_paise, max(included_count, 1))[0]
                msg.proposal_card = PilotProposalCard(
                    proposal=proposal,
                    participants=participants,
                    estimated_share_paise=est_paise,
                    yes_count=yes_count,
                    no_count=no_count,
                    pending_count=pending_count,
                    can_confirm=(proposal.status == ExpenseProposal.Status.AWAITING_PAYER),
                    can_finalize=(proposal.status == ExpenseProposal.Status.COLLECTING_CONSENT),
                    can_cancel=(
                        proposal.status in {
                            ExpenseProposal.Status.AWAITING_PAYER,
                            ExpenseProposal.Status.COLLECTING_CONSENT,
                        }
                    ),
                    has_qr=image_field_exists(proposal.qr_image),
                    current_now=group_now(proposal.group),
                    ask_url=reverse("expenses:proposal_ask_consent", args=[proposal.group_id, proposal.pk]),
                    confirm_url=reverse("expenses:proposal_confirm_direct", args=[proposal.group_id, proposal.pk]),
                    finalize_url=reverse("expenses:proposal_finalize", args=[proposal.group_id, proposal.pk]),
                    cancel_url=reverse("expenses:proposal_cancel", args=[proposal.group_id, proposal.pk]),
                    expenses_url=reverse("expenses:dashboard", args=[proposal.group_id]),
                )
        sid = payload.get("share_id")
        eid = payload.get("expense_id")
        share = shares_by_id.get(sid) if isinstance(sid, int) and not isinstance(sid, bool) else None
        expense = (
            share.expense
            if share is not None
            else (expenses_by_id.get(eid) if isinstance(eid, int) and not isinstance(eid, bool) else None)
        )

        event = str(payload.get("event") or "")
        text_lower = (msg.text or "").lower()
        is_all_settled = (
            event in {"all_settled", "expense_settled"}
            or "everyone paid" in text_lower
            or "everyone has paid" in text_lower
            or (expense is not None and msg.dedupe_key.startswith("settled:"))
        )
        if share is not None and share.status == ExpenseShare.Status.AWAITING_REVIEW and share.expense.payer.user_id == viewer.pk:
            category = "needs_you"
        elif is_all_settled or (share is not None and share.status == ExpenseShare.Status.PAID) or "paid" in text_lower:
            category = "paid"
        elif expense is not None or "requested" in text_lower:
            category = "request"
        else:
            category = "note"

        direct_chat_url = ""
        if share is not None:
            other_uid = (
                share.member.user_id
                if share.expense.payer.user_id == viewer.pk
                else share.expense.payer.user_id
            )
            dkey = peer_keys.get(other_uid)
            conv_id = conv_by_key.get(dkey) if dkey else None
            if conv_id:
                direct_chat_url = reverse("chat:chat_detail", args=[conv_id])

        msg.pilot_note_card = PilotNoteCard(
            expense=expense,
            share=share,
            category=category,
            is_all_settled=is_all_settled,
            expenses_url=(
                reverse("expenses:dashboard", args=[expense.group_id]) if expense is not None else ""
            ),
            direct_chat_url=direct_chat_url,
        )
    return messages


def pilot_summary_for_user(user: User) -> PilotSummary:
    """Compute cross-group owed/owing totals and open requests directly from persisted shares."""
    active_statuses = [ExpenseShare.Status.PENDING, ExpenseShare.Status.AWAITING_REVIEW]

    owed_shares = list(
        ExpenseShare.objects.filter(
            expense__payer__user=user,
            expense__status=Expense.Status.OPEN,
            status__in=active_statuses,
        ).only("amount_paise")
    )
    you_owe_shares = list(
        ExpenseShare.objects.filter(
            member__user=user,
            expense__status=Expense.Status.OPEN,
            status__in=active_statuses,
        ).only("amount_paise")
    )

    open_expenses = list(
        Expense.objects.filter(
            payer__user=user,
            status=Expense.Status.OPEN,
        )
        .select_related("group", "payer")
        .prefetch_related(
            Prefetch(
                "shares",
                queryset=ExpenseShare.objects.select_related("member").order_by("pk"),
            )
        )
        .order_by("-created_at", "-pk")
    )

    now_by_group: dict[int, object] = {}
    open_request_cards: list[PilotOpenRequestSummary] = []
    for expense in open_expenses:
        if expense.group_id not in now_by_group:
            now_by_group[expense.group_id] = group_now(expense.group)
        current_now = now_by_group[expense.group_id]

        collected_paise = 0
        collectable_paise = 0
        paid_count = 0
        active_count = 0
        has_overdue = False

        for share in expense.shares.all():
            if share.is_overdue(current_now):
                has_overdue = True
            if share.status != ExpenseShare.Status.WAIVED:
                active_count += 1
                collectable_paise += share.amount_paise
            if share.status == ExpenseShare.Status.PAID:
                paid_count += 1
                collected_paise += share.amount_paise

        progress_percent = round((collected_paise * 100) / collectable_paise) if collectable_paise else 0
        open_request_cards.append(
            PilotOpenRequestSummary(
                expense=expense,
                collected_paise=collected_paise,
                collectable_paise=collectable_paise,
                paid_count=paid_count,
                active_count=active_count,
                progress_percent=progress_percent,
                has_overdue=has_overdue,
            )
        )

    return PilotSummary(
        owed_to_you_paise=sum(s.amount_paise for s in owed_shares),
        owed_to_you_count=len(owed_shares),
        you_owe_paise=sum(s.amount_paise for s in you_owe_shares),
        you_owe_count=len(you_owe_shares),
        open_requests=open_request_cards,
    )
