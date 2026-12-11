from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import threading
from typing import TypedDict

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone
from langgraph.graph import END, START, StateGraph

from accounts.models import User
from chat.models import Conversation, Group, Membership, Message
from chat.services import get_or_create_direct_conversation, get_or_create_pilot_conversation, post_pilot_card
from expenses import clock
from expenses.models import Expense, ExpenseProposal, ExpenseShare
from expenses.notify import format_ist_deadline
from expenses.proposals import create_expense_proposal, set_reminder_lead_time
from expenses.splits import InvalidSplit, equal_split, format_rupees, upi_link
from payments.services import PaymentLinkError, create_share_payment_link
from .deadlines import parse_deadline_text, parse_rupees_to_paise
from .llm import AgentExtractionError, ExtractedCommand, TextExtractor, get_text_extractor
from .models import AgentRunLog

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentOutcome:
    status: str
    intent: str
    reply_text: str
    proposal_id: int | None = None
    share_id: int | None = None


class AgentState(TypedDict, total=False):
    user_id: int
    conversation_id: int
    group_id: int | None
    source_message_id: int | None
    raw_text: str
    extracted: ExtractedCommand | None
    member_names: list[str]
    resolved_participant_ids: list[int]
    resolved_total_paise: int | None
    resolved_due_at_iso: str
    resolved_heads_up_minutes: int
    resolved_share_id: int | None
    resolved_expense_id: int | None
    assumption_note: str
    questions: list[str]
    reply_text: str
    status: str
    proposal_id: int | None
    backend: str


def _resolve_names_in_group(
    *,
    names: list[str],
    members: list[Membership],
    actor_member: Membership,
) -> tuple[list[int], list[str]]:
    resolved_ids: list[int] = []
    questions: list[str] = []
    non_actor = [m for m in members if m.pk != actor_member.pk]

    for raw_name in names:
        needle = raw_name.strip().lower()
        if not needle:
            continue
        if needle == actor_member.display_name.strip().lower():
            continue

        exact = [m for m in non_actor if m.display_name.strip().lower() == needle]
        if len(exact) == 1:
            if exact[0].pk not in resolved_ids:
                resolved_ids.append(exact[0].pk)
            continue

        prefix = [m for m in non_actor if m.display_name.strip().lower().startswith(needle)]
        if len(prefix) == 1:
            if prefix[0].pk not in resolved_ids:
                resolved_ids.append(prefix[0].pk)
            continue
        if len(prefix) > 1:
            candidates = ", ".join(m.display_name for m in prefix)
            questions.append(f"'{raw_name}' matched multiple members ({candidates}). Please spell out which one.")
            continue

        available = ", ".join(m.display_name for m in non_actor) or "none yet"
        questions.append(f"I don't see '{raw_name}' in this group (members: {available}).")

    return resolved_ids, questions


def _post_agent_reply(
    *,
    user: User,
    target_conv: Conversation,
    text: str,
    payload: dict,
    dedupe_key: str,
) -> None:
    if target_conv.kind == Conversation.Kind.DIRECT:
        post_pilot_card(
            conversation=target_conv,
            kind=Message.Kind.PILOT,
            text=text[:500],
            payload=payload,
            dedupe_key=dedupe_key,
        )
        return

    pilot_conv = get_or_create_pilot_conversation(user=user)
    post_pilot_card(
        conversation=pilot_conv,
        kind=Message.Kind.PILOT,
        text=text[:500],
        payload=payload,
        dedupe_key=dedupe_key,
    )


def _find_target_group_for_user(*, user: User, conversation: Conversation) -> Group | None:
    if conversation.kind == Conversation.Kind.GROUP and conversation.group_id:
        return conversation.group
    if conversation.kind == Conversation.Kind.DIRECT:
        peer_ids = list(
            conversation.members.exclude(user=user).values_list("user_id", flat=True)[:2]
        )
        if peer_ids:
            shared = (
                Group.objects.filter(memberships__user=user)
                .filter(memberships__user_id=peer_ids[0])
                .distinct()
                .order_by("-pk")
            )
            if shared.count() == 1:
                return shared.first()
    memberships = Group.objects.filter(memberships__user=user).order_by("-pk")
    if memberships.count() == 1:
        return memberships.first()
    return None


def _build_graph(extractor: TextExtractor):
    def extract_node(state: AgentState) -> dict:
        try:
            cmd = extractor.extract(
                text=state["raw_text"],
                member_names=state.get("member_names") or [],
            )
        except AgentExtractionError as exc:
            return {
                "extracted": ExtractedCommand(intent="unknown"),
                "questions": [f"{exc} You can use the 'Request payment' button anytime."],
                "status": AgentRunLog.Status.FAILED,
                "backend": getattr(extractor, "backend_name", "unknown"),
            }
        return {
            "extracted": cmd,
            "backend": getattr(extractor, "backend_name", "unknown"),
        }

    def resolve_node(state: AgentState) -> dict:
        if state.get("status") == AgentRunLog.Status.FAILED or state.get("questions"):
            return {}

        cmd = state["extracted"]
        if cmd is None or cmd.intent == "unknown":
            msg = (
                cmd.clarification_needed
                if cmd and cmd.clarification_needed
                else "Try saying: '@pilot I paid ₹500 for dinner, splitters Aman and Kabir, deadline tomorrow 6pm'."
            )
            return {"questions": [msg], "status": AgentRunLog.Status.CLARIFY}

        user = User.objects.get(pk=state["user_id"])
        conv = Conversation.objects.select_related("group").get(pk=state["conversation_id"])

        if cmd.intent == "create_expense":
            group_id = state.get("group_id")
            if not group_id:
                group = _find_target_group_for_user(user=user, conversation=conv)
                if group is None:
                    return {
                        "questions": [
                            "Send your '@pilot I paid ...' command inside the specific group chat so I know which members to split between."
                        ],
                        "status": AgentRunLog.Status.CLARIFY,
                    }
                group_id = group.pk
            else:
                group = Group.objects.get(pk=group_id)

            actor_member = Membership.objects.filter(group=group, user=user).first()
            if actor_member is None:
                return {"questions": ["You must be a member of this group."], "status": AgentRunLog.Status.FAILED}

            members = list(Membership.objects.filter(group=group).order_by("pk"))
            participant_ids, name_questions = _resolve_names_in_group(
                names=cmd.participant_names,
                members=members,
                actor_member=actor_member,
            )
            if name_questions:
                return {"questions": name_questions, "status": AgentRunLog.Status.CLARIFY}
            if not participant_ids:
                available = ", ".join(m.display_name for m in members if m.pk != actor_member.pk) or "none yet"
                return {
                    "questions": [
                        f"Who should split this expense? Mention names from this group ({available})."
                    ],
                    "status": AgentRunLog.Status.CLARIFY,
                }

            unit_paise = parse_rupees_to_paise(cmd.amount_text)
            if unit_paise is None:
                return {
                    "questions": ["I couldn't read a valid rupee amount. Try e.g. '₹500' or '₹250 each'."],
                    "status": AgentRunLog.Status.CLARIFY,
                }

            include_payer = not cmd.excludes_payer
            count = len(participant_ids) + (1 if include_payer else 0)
            if cmd.per_person:
                total_paise = unit_paise * count
                assumption = f"Interpreted {format_rupees(unit_paise)} per person across {count} people."
            else:
                total_paise = unit_paise
                parts = equal_split(total_paise, count)
                role_label = "including you" if include_payer else "excluding you"
                assumption = f"Equal split of {format_rupees(total_paise)} across {count} ({role_label}: ~{format_rupees(parts[0])} each)."

            ref_now = clock.now(group)
            due_at = parse_deadline_text(cmd.deadline_text, reference_now=ref_now)
            if due_at is None:
                return {
                    "questions": [
                        "When is the payment deadline? Include a future date or time like 'today 8pm', 'tomorrow 6pm', or '15 Dec 18:00'."
                    ],
                    "status": AgentRunLog.Status.CLARIFY,
                }

            heads_up = cmd.heads_up_minutes if cmd.heads_up_minutes is not None else 10
            if not (0 <= heads_up <= 1440):
                heads_up = 10

            return {
                "group_id": group.pk,
                "resolved_participant_ids": participant_ids,
                "resolved_total_paise": total_paise,
                "resolved_due_at_iso": due_at.isoformat(),
                "resolved_heads_up_minutes": heads_up,
                "assumption_note": assumption,
                "questions": [],
            }

        if cmd.intent == "pay_share":
            qs = ExpenseShare.objects.filter(
                member__user=user,
                expense__status=Expense.Status.OPEN,
                status=ExpenseShare.Status.PENDING,
            ).select_related("expense", "expense__group", "expense__payer", "member")

            if conv.kind == Conversation.Kind.DIRECT:
                peer_ids = list(conv.members.exclude(user=user).values_list("user_id", flat=True)[:2])
                if peer_ids:
                    qs = qs.filter(expense__payer__user_id=peer_ids[0])
            elif state.get("group_id"):
                qs = qs.filter(expense__group_id=state["group_id"])

            if cmd.payee_name:
                qs = qs.filter(expense__payer__display_name__icontains=cmd.payee_name.strip())
            if cmd.target_title:
                narrowed = qs.filter(expense__title__icontains=cmd.target_title.strip())
                if narrowed.exists():
                    qs = narrowed

            shares = list(qs.order_by("expense__due_at", "pk"))
            if not shares:
                return {
                    "questions": ["You have no matching pending shares right now."],
                    "status": AgentRunLog.Status.CLARIFY,
                }
            if len(shares) > 1:
                listing = "; ".join(
                    f"{s.expense.title} ({format_rupees(s.amount_paise)} to {s.expense.payer.display_name})"
                    for s in shares[:4]
                )
                return {
                    "questions": [f"You have multiple unpaid shares ({listing}). Mention the expense name to pick one."],
                    "status": AgentRunLog.Status.CLARIFY,
                }
            return {
                "resolved_share_id": shares[0].pk,
                "group_id": shares[0].expense.group_id,
                "questions": [],
            }

        if cmd.intent == "set_reminder":
            minutes = cmd.heads_up_minutes
            if minutes is None or not (1 <= minutes <= 1440):
                return {
                    "questions": ["Tell me how many minutes before the deadline you want a reminder (e.g. '25 minutes before deadline')."],
                    "status": AgentRunLog.Status.CLARIFY,
                }
            # Try debtor's pending shares first, then payer's open expenses
            share_qs = ExpenseShare.objects.filter(
                member__user=user,
                expense__status=Expense.Status.OPEN,
                status=ExpenseShare.Status.PENDING,
            ).select_related("expense", "expense__group", "expense__payer", "member")
            if conv.kind == Conversation.Kind.DIRECT:
                peer_ids = list(conv.members.exclude(user=user).values_list("user_id", flat=True)[:2])
                if peer_ids:
                    share_qs = share_qs.filter(expense__payer__user_id=peer_ids[0])
            elif state.get("group_id"):
                share_qs = share_qs.filter(expense__group_id=state["group_id"])
            if cmd.target_title:
                narrowed = share_qs.filter(expense__title__icontains=cmd.target_title.strip())
                if narrowed.exists():
                    share_qs = narrowed
            debtor_shares = list(share_qs.order_by("expense__due_at", "pk"))
            if len(debtor_shares) == 1:
                return {
                    "resolved_share_id": debtor_shares[0].pk,
                    "resolved_heads_up_minutes": minutes,
                    "group_id": debtor_shares[0].expense.group_id,
                    "questions": [],
                }

            exp_qs = Expense.objects.filter(
                payer__user=user,
                status=Expense.Status.OPEN,
            ).select_related("group", "payer")
            if state.get("group_id"):
                exp_qs = exp_qs.filter(group_id=state["group_id"])
            if cmd.target_title:
                narrowed_exp = exp_qs.filter(title__icontains=cmd.target_title.strip())
                if narrowed_exp.exists():
                    exp_qs = narrowed_exp
            payer_expenses = list(exp_qs.order_by("-created_at", "-pk"))
            if len(payer_expenses) == 1:
                return {
                    "resolved_expense_id": payer_expenses[0].pk,
                    "resolved_heads_up_minutes": minutes,
                    "group_id": payer_expenses[0].group_id,
                    "questions": [],
                }

            return {
                "questions": ["Tell me which open expense or share to update the reminder timing for."],
                "status": AgentRunLog.Status.CLARIFY,
            }

        return {"questions": ["Unsupported command."], "status": AgentRunLog.Status.CLARIFY}

    def act_node(state: AgentState) -> dict:
        user = User.objects.get(pk=state["user_id"])
        conv = Conversation.objects.get(pk=state["conversation_id"])
        source_msg = Message.objects.filter(pk=state.get("source_message_id")).first() if state.get("source_message_id") else None
        nonce = f"msg:{source_msg.pk}" if source_msg else f"ts:{timezone.now().timestamp()}"

        questions = state.get("questions") or []
        if questions:
            reply_text = " ".join(questions)[:500]
            _post_agent_reply(
                user=user,
                target_conv=conv if conv.kind == Conversation.Kind.DIRECT else get_or_create_pilot_conversation(user=user),
                text=reply_text,
                payload={"event": "agent_clarify", "group_id": state.get("group_id")},
                dedupe_key=f"agent:clarify:{nonce}",
            )
            return {
                "reply_text": reply_text,
                "status": state.get("status") or AgentRunLog.Status.CLARIFY,
            }

        cmd = state["extracted"]
        assert cmd is not None

        if cmd.intent == "create_expense":
            group = Group.objects.get(pk=state["group_id"])
            payer = Membership.objects.get(group=group, user=user)
            due_at = datetime.fromisoformat(state["resolved_due_at_iso"])
            try:
                proposal = create_expense_proposal(
                    group=group,
                    payer=payer,
                    title=cmd.title or "Shared expense",
                    total_paise=int(state["resolved_total_paise"]),
                    due_at=due_at,
                    participant_ids=state["resolved_participant_ids"],
                    split_mode="equal",
                    include_payer=not cmd.excludes_payer,
                    heads_up_minutes=int(state.get("resolved_heads_up_minutes", 10)),
                    source_message=source_msg,
                    assumption_note=state.get("assumption_note", ""),
                    raw_prompt=state["raw_text"],
                )
            except (ValueError, InvalidSplit) as exc:
                err_text = f"Could not stage proposal: {exc}"[:500]
                _post_agent_reply(
                    user=user,
                    target_conv=get_or_create_pilot_conversation(user=user),
                    text=err_text,
                    payload={"event": "agent_error", "group_id": group.pk},
                    dedupe_key=f"agent:err:{nonce}",
                )
                return {"reply_text": err_text, "status": AgentRunLog.Status.FAILED}

            return {
                "reply_text": f"Prepared proposal '{proposal.title}' in your Pilot thread. Tap Confirm to ask splitters.",
                "status": AgentRunLog.Status.PROPOSED,
                "proposal_id": proposal.pk,
            }

        if cmd.intent == "pay_share":
            share = ExpenseShare.objects.select_related("expense", "expense__group", "expense__payer", "member").get(
                pk=state["resolved_share_id"]
            )
            method = cmd.preferred_method or share.member.preferred_payment_method
            dm = get_or_create_direct_conversation(user_a=share.expense.payer.user, user_b=user)

            if share.expense.group.payment_mode == Group.PaymentMode.DEMO and method in {"", "razorpay_demo"}:
                try:
                    share = create_share_payment_link(
                        share=share,
                        callback_base_url=settings.PUBLIC_BASE_URL or "http://127.0.0.1:8000",
                    )
                    link_note = (
                        f"Ready to pay {format_rupees(share.amount_paise)} for {share.expense.title} "
                        f"via Razorpay (demo): {share.razorpay_link_url or 'Use the Pay button on the card below.'}"
                    )
                except PaymentLinkError as exc:
                    link_note = f"Demo payment link isn't available right now ({exc}). Use the payment card below."
            else:
                link_url = upi_link(share)
                if link_url:
                    link_note = (
                        f"Open your UPI app to pay {format_rupees(share.amount_paise)} for {share.expense.title}, "
                        f"then upload the screenshot on the card: {link_url}"
                    )
                else:
                    link_note = (
                        f"Use {share.expense.payer.display_name}'s QR on the payment card for "
                        f"{format_rupees(share.amount_paise)} ({share.expense.title}), then upload your screenshot."
                    )

            target = conv if conv.kind == Conversation.Kind.DIRECT else dm
            _post_agent_reply(
                user=user,
                target_conv=target,
                text=link_note[:500],
                payload={
                    "event": "agent_pay_ready",
                    "expense_id": share.expense_id,
                    "share_id": share.pk,
                    "group_id": share.expense.group_id,
                    "pay_url": share.razorpay_link_url or upi_link(share),
                },
                dedupe_key=f"agent:pay:{nonce}",
            )
            return {
                "reply_text": link_note[:500],
                "status": AgentRunLog.Status.ACTED,
            }

        if cmd.intent == "set_reminder":
            minutes = int(state["resolved_heads_up_minutes"])
            if state.get("resolved_share_id"):
                share = ExpenseShare.objects.select_related("expense", "expense__group", "member").get(
                    pk=state["resolved_share_id"]
                )
                set_reminder_lead_time(actor=share.member, minutes_before=minutes, share_id=share.pk)
                note = (
                    f"Reminder updated: I'll nudge you {minutes} minutes before "
                    f"{share.expense.title} is due ({format_ist_deadline(share.expense.due_at)})."
                )
                target = conv if conv.kind == Conversation.Kind.DIRECT else get_or_create_pilot_conversation(user=user)
                payload = {
                    "event": "reminder_lead_updated",
                    "expense_id": share.expense_id,
                    "share_id": share.pk,
                    "group_id": share.expense.group_id,
                }
            else:
                expense = Expense.objects.select_related("group", "payer").get(pk=state["resolved_expense_id"])
                set_reminder_lead_time(actor=expense.payer, minutes_before=minutes, expense_id=expense.pk)
                note = (
                    f"Heads-up timing updated for {expense.title}: unpaid members will be reminded "
                    f"{minutes} minutes before {format_ist_deadline(expense.due_at)}."
                )
                target = get_or_create_pilot_conversation(user=user)
                payload = {
                    "event": "reminder_lead_updated",
                    "expense_id": expense.pk,
                    "group_id": expense.group_id,
                }

            _post_agent_reply(
                user=user,
                target_conv=target,
                text=note[:500],
                payload=payload,
                dedupe_key=f"agent:rem:{nonce}",
            )
            return {"reply_text": note[:500], "status": AgentRunLog.Status.ACTED}

        return {"reply_text": "No action taken.", "status": AgentRunLog.Status.CLARIFY}

    builder = StateGraph(AgentState)
    builder.add_node("extract", extract_node)
    builder.add_node("resolve", resolve_node)
    builder.add_node("act", act_node)
    builder.add_edge(START, "extract")
    builder.add_edge("extract", "resolve")
    builder.add_edge("resolve", "act")
    builder.add_edge("act", END)
    return builder.compile()


def process_pilot_command(
    *,
    user: User,
    conversation: Conversation,
    text: str,
    source_message: Message | None = None,
    extractor: TextExtractor | None = None,
) -> AgentOutcome:
    """Execute one bounded @pilot natural-language run safely via LangGraph."""
    since = timezone.now() - timedelta(hours=1)
    recent_count = AgentRunLog.objects.filter(user=user, created_at__gte=since).count()
    if recent_count >= settings.AGENT_HOURLY_LIMIT:
        msg = "You've reached the hourly @pilot limit. Use the Request payment form or try again later."
        _post_agent_reply(
            user=user,
            target_conv=conversation if conversation.kind == Conversation.Kind.DIRECT else get_or_create_pilot_conversation(user=user),
            text=msg,
            payload={"event": "agent_rate_limit"},
            dedupe_key=f"agent:rl:{source_message.pk if source_message else timezone.now().timestamp()}",
        )
        AgentRunLog.objects.create(
            user=user,
            conversation=conversation,
            source_message=source_message,
            intent="rate_limit",
            status=AgentRunLog.Status.RATE_LIMITED,
            backend="guard",
        )
        return AgentOutcome(status=AgentRunLog.Status.RATE_LIMITED, intent="rate_limit", reply_text=msg)

    target_group = _find_target_group_for_user(user=user, conversation=conversation)
    member_names: list[str] = []
    if target_group is not None:
        member_names = list(
            Membership.objects.filter(group=target_group).order_by("pk").values_list("display_name", flat=True)
        )

    active_extractor = extractor or get_text_extractor()
    graph = _build_graph(active_extractor)
    final_state = graph.invoke(
        {
            "user_id": user.pk,
            "conversation_id": conversation.pk,
            "group_id": target_group.pk if target_group else None,
            "source_message_id": source_message.pk if source_message else None,
            "raw_text": text,
            "member_names": member_names,
            "questions": [],
        }
    )

    cmd = final_state.get("extracted")
    intent = cmd.intent if cmd else "unknown"
    status = final_state.get("status") or AgentRunLog.Status.CLARIFY
    AgentRunLog.objects.create(
        user=user,
        conversation=conversation,
        source_message=source_msg_or_none(source_message),
        intent=intent,
        status=status,
        backend=final_state.get("backend") or getattr(active_extractor, "backend_name", ""),
    )
    return AgentOutcome(
        status=status,
        intent=intent,
        reply_text=final_state.get("reply_text") or "",
        proposal_id=final_state.get("proposal_id"),
        share_id=final_state.get("resolved_share_id"),
    )


def source_msg_or_none(msg: Message | None) -> Message | None:
    return msg


def is_pilot_invocation(text: str) -> bool:
    stripped = (text or "").strip().lower()
    return stripped.startswith("@pilot") or stripped.startswith("hey pilot")


def trigger_pilot_command_async(*, user_id: int, conversation_id: int, message_id: int, text: str) -> None:
    """Schedule process_pilot_command in a daemon thread after commit (or synchronously if configured)."""
    def _runner():
        close_old_connections()
        try:
            user = User.objects.get(pk=user_id)
            conv = Conversation.objects.get(pk=conversation_id)
            msg = Message.objects.filter(pk=message_id).first()
            process_pilot_command(
                user=user,
                conversation=conv,
                text=text,
                source_message=msg,
            )
        except Exception:
            logger.exception("Background @pilot execution failed for message_id=%s", message_id)
        finally:
            close_old_connections()

    if getattr(settings, "AGENT_RUN_SYNC", False):
        transaction.on_commit(_runner)
    else:
        transaction.on_commit(lambda: threading.Thread(target=_runner, daemon=True).start())
