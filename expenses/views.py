import uuid

from django.contrib import messages as django_messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from chat.models import Group
from chat.selectors import get_membership_or_404
from chat.services import get_or_create_direct_conversation
from chat.uploads import serve_private_image
from .clock import is_simulated, ist_timezone, now as group_now, today as group_today
from .forms import ExpenseRequestForm, format_paise_input
from .models import ExpenseDraft, ExpenseProposal, ExpenseShare, PaymentProof
from .proposals import (
    NotProposalParticipant,
    cancel_proposal,
    finalize_proposal,
    respond_to_proposal,
    set_preferred_payment_method,
    start_proposal_consent,
)
from .reminders import (
    DemoClockError,
    NotDemoOrganiser,
    advance_demo_clock,
    reset_demo_clock,
    send_manual_reminder,
)
from .selectors import build_dashboard_summary, build_draft_preview, get_expense_for_group_or_404, get_payer_draft_or_404
from .services import (
    InvalidExpense,
    InvalidExpenseState,
    NotExpensePayer,
    NotShareDebtor,
    ProofError,
    cancel_expense,
    confirm_payment_proof,
    confirm_expense_draft,
    create_expense_draft,
    reject_payment_proof,
    submit_payment_proof,
)
from .splits import InvalidSplit
from .uploads import InvalidUpload, serve_private_proof_image


def _load_optional_unconsumed_draft(group, payer, raw_draft_id: str) -> ExpenseDraft | None:
    if not raw_draft_id:
        return None
    try:
        parsed = uuid.UUID(raw_draft_id.strip())
    except ValueError:
        return None
    return ExpenseDraft.objects.filter(
        group=group,
        payer=payer,
        request_id=parsed,
        consumed_at__isnull=True,
    ).first()


def _initial_from_draft(draft: ExpenseDraft) -> dict:
    due_local = timezone.localtime(draft.due_at, ist_timezone())
    initial = {
        "title": draft.title,
        "total_rupees": format_paise_input(draft.total_paise),
        "due_date": due_local.date(),
        "due_time": due_local.time().replace(second=0, microsecond=0),
        "split_mode": draft.split_mode,
        "include_payer": draft.include_payer,
        "payer_amount_rupees": format_paise_input(draft.payer_share_paise) if draft.include_payer else "",
        "participants": [int(item["member_id"]) for item in draft.participant_shares],
    }
    if draft.split_mode == "custom":
        for item in draft.participant_shares:
            initial[f"custom_amount_{int(item['member_id'])}"] = format_paise_input(int(item["amount_paise"]))
    return initial


@login_required
@require_GET
def dashboard(request, group_id: int):
    member = get_membership_or_404(request.user, group_id)
    summary = build_dashboard_summary(member.group, member)
    return render(
        request,
        "expenses/dashboard.html",
        {
            "group": member.group,
            "member": member,
            "summary": summary,
            "group_now": group_now(member.group),
            "group_today": group_today(member.group),
            "is_simulated_clock": is_simulated(member.group),
            "is_demo_organiser": (
                member.group.payment_mode == Group.PaymentMode.DEMO
                and member.group.created_by_id == request.user.pk
            ),
            "active_nav": "expenses",
            "active_expenses_url": reverse("expenses:dashboard", args=[member.group_id]),
        },
    )


@login_required
@require_GET
def dashboard_partial(request, group_id: int):
    member = get_membership_or_404(request.user, group_id)
    summary = build_dashboard_summary(member.group, member)
    return render(
        request,
        "expenses/_dashboard_content.html",
        {
            "group": member.group,
            "member": member,
            "summary": summary,
            "group_now": group_now(member.group),
            "group_today": group_today(member.group),
            "is_simulated_clock": is_simulated(member.group),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def expense_new(request, group_id: int):
    member = get_membership_or_404(request.user, group_id)
    group = member.group
    has_other_members = group.memberships.exclude(pk=member.pk).exists()
    raw_draft = request.POST.get("draft_id", "") if request.method == "POST" else request.GET.get("draft", "")
    source_draft = _load_optional_unconsumed_draft(group, member, raw_draft)

    form_kwargs = {
        "group": group,
        "payer": member,
        "allow_existing_qr": source_draft is not None,
    }
    if request.method == "GET" and source_draft is not None:
        form_kwargs["initial"] = _initial_from_draft(source_draft)

    form = ExpenseRequestForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        **form_kwargs,
    )
    if form.is_valid():
        try:
            draft = create_expense_draft(
                group=group,
                payer=member,
                title=form.cleaned_data["title"],
                total_paise=form.cleaned_data["total_paise"],
                due_at=form.cleaned_data["due_at"],
                participant_ids=form.cleaned_data["participants"],
                split_mode=form.cleaned_data["split_mode"],
                include_payer=bool(form.cleaned_data.get("include_payer")),
                payer_share_paise=form.cleaned_data.get("payer_share_paise"),
                custom_amounts=form.cleaned_data.get("custom_amounts"),
                qr_file=form.cleaned_data.get("qr_file"),
                source_draft=source_draft,
            )
        except (InvalidExpense, InvalidSplit, InvalidUpload) as exc:
            form.add_error(None, str(exc))
        else:
            return redirect("expenses:expense_preview", group_id=group.pk, request_id=draft.request_id)

    return render(
        request,
        "expenses/expense_form.html",
        {
            "group": group,
            "member": member,
            "form": form,
            "has_other_members": has_other_members,
            "source_draft": source_draft,
            "active_nav": "expenses",
            "active_expenses_url": reverse("expenses:dashboard", args=[group.pk]),
        },
    )


@login_required
@require_GET
def expense_preview(request, group_id: int, request_id: uuid.UUID):
    member = get_membership_or_404(request.user, group_id)
    draft = get_payer_draft_or_404(member.group, member, request_id)
    if draft.consumed_at is not None:
        return redirect("expenses:dashboard", group_id=member.group_id)
    preview = build_draft_preview(draft)
    return render(
        request,
        "expenses/expense_preview.html",
        {
            "group": member.group,
            "member": member,
            "preview": preview,
            "confirm_error": "",
            "active_nav": "expenses",
            "active_expenses_url": reverse("expenses:dashboard", args=[member.group_id]),
        },
    )


@login_required
@require_POST
def expense_confirm(request, group_id: int):
    member = get_membership_or_404(request.user, group_id)
    raw_request_id = (request.POST.get("request_id") or "").strip()
    try:
        request_id = uuid.UUID(raw_request_id)
    except ValueError:
        return HttpResponseBadRequest("Invalid expense confirmation request ID.", content_type="text/plain")

    try:
        confirm_expense_draft(group=member.group, payer=member, request_id=request_id)
    except ExpenseDraft.DoesNotExist as exc:
        raise Http404("Expense preview not found.") from exc
    except (InvalidExpense, InvalidSplit, InvalidUpload, RuntimeError):
        draft = get_payer_draft_or_404(member.group, member, request_id)
        preview = build_draft_preview(draft)
        return render(
            request,
            "expenses/expense_preview.html",
            {
                "group": member.group,
                "member": member,
                "preview": preview,
                "confirm_error": "Could not send payment requests right now. Nothing was saved or sent—please retry.",
                "active_nav": "expenses",
                "active_expenses_url": reverse("expenses:dashboard", args=[member.group_id]),
            },
        )
    return redirect("expenses:dashboard", group_id=member.group_id)


@login_required
@require_GET
def draft_qr(request, group_id: int, request_id: uuid.UUID):
    member = get_membership_or_404(request.user, group_id)
    draft = get_payer_draft_or_404(member.group, member, request_id)
    return serve_private_image(draft.qr_image, "No QR image uploaded for this draft.")


@login_required
@require_POST
def expense_cancel(request, group_id: int, expense_id: int):
    member = get_membership_or_404(request.user, group_id)
    expense = get_expense_for_group_or_404(member.group, expense_id)
    try:
        cancel_expense(expense=expense, actor=member)
    except NotExpensePayer as exc:
        return HttpResponseForbidden(str(exc), content_type="text/plain")
    except InvalidExpenseState as exc:
        return HttpResponseBadRequest(str(exc), content_type="text/plain")
    return redirect("expenses:dashboard", group_id=member.group_id)


@login_required
@require_GET
def expense_qr(request, group_id: int, expense_id: int):
    member = get_membership_or_404(request.user, group_id)
    expense = get_expense_for_group_or_404(member.group, expense_id)
    return serve_private_image(expense.qr_image, "No QR image uploaded for this expense.")


def _proof_redirect(request, *, share: ExpenseShare):
    next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    payer_user = share.expense.payer.user
    debtor_user = share.member.user
    if payer_user.pk != debtor_user.pk:
        dm = get_or_create_direct_conversation(user_a=payer_user, user_b=debtor_user)
        return redirect("chat:chat_detail", conversation_id=dm.pk)
    return redirect("expenses:dashboard", group_id=share.expense.group_id)


@login_required
@require_POST
def share_proof_submit(request, group_id: int, share_id: int):
    member = get_membership_or_404(request.user, group_id)
    share = get_object_or_404(
        ExpenseShare.objects.select_related("expense__group", "expense__payer__user", "member__user"),
        pk=share_id,
        expense__group=member.group,
    )
    if share.member_id != member.pk:
        return HttpResponseForbidden("Only the assigned debtor can upload payment proof.", content_type="text/plain")

    try:
        submit_payment_proof(
            share=share,
            actor=member,
            uploaded_file=request.FILES.get("screenshot"),
            note=request.POST.get("note", ""),
        )
    except NotShareDebtor as exc:
        return HttpResponseForbidden(str(exc), content_type="text/plain")
    except (ProofError, InvalidExpenseState, InvalidUpload) as exc:
        django_messages.error(request, str(exc))
    else:
        django_messages.success(request, "Screenshot sent to payer for confirmation.")
    return _proof_redirect(request, share=share)


@login_required
@require_GET
def proof_image(request, group_id: int, proof_id: int):
    member = get_membership_or_404(request.user, group_id)
    proof = get_object_or_404(
        PaymentProof.objects.select_related("share__member", "share__expense__payer"),
        pk=proof_id,
        share__expense__group=member.group,
    )
    if member.pk not in {proof.share.member_id, proof.share.expense.payer_id}:
        raise Http404("Proof image not found.")
    return serve_private_proof_image(proof)


@login_required
@require_POST
def proof_confirm(request, group_id: int, proof_id: int):
    member = get_membership_or_404(request.user, group_id)
    proof = get_object_or_404(
        PaymentProof.objects.select_related(
            "share__member__user",
            "share__expense__group",
            "share__expense__payer__user",
        ),
        pk=proof_id,
        share__expense__group=member.group,
    )
    if proof.share.expense.payer_id != member.pk:
        return HttpResponseForbidden("Only the expense payer can confirm this screenshot.", content_type="text/plain")

    try:
        confirm_payment_proof(proof=proof, actor=member)
    except NotExpensePayer as exc:
        return HttpResponseForbidden(str(exc), content_type="text/plain")
    except (InvalidExpenseState, ProofError) as exc:
        django_messages.error(request, str(exc))
    else:
        django_messages.success(
            request,
            f"Confirmed payment from {proof.share.member.display_name}.",
        )
    return _proof_redirect(request, share=proof.share)


@login_required
@require_POST
def proof_reject(request, group_id: int, proof_id: int):
    member = get_membership_or_404(request.user, group_id)
    proof = get_object_or_404(
        PaymentProof.objects.select_related(
            "share__member__user",
            "share__expense__group",
            "share__expense__payer__user",
        ),
        pk=proof_id,
        share__expense__group=member.group,
    )
    if proof.share.expense.payer_id != member.pk:
        return HttpResponseForbidden("Only the expense payer can reject this screenshot.", content_type="text/plain")

    try:
        reject_payment_proof(
            proof=proof,
            actor=member,
            reason=request.POST.get("reason", ""),
        )
    except NotExpensePayer as exc:
        return HttpResponseForbidden(str(exc), content_type="text/plain")
    except (InvalidExpenseState, ProofError) as exc:
        django_messages.error(request, str(exc))
    else:
        django_messages.info(
            request,
            f"Rejected screenshot from {proof.share.member.display_name}.",
        )
    return _proof_redirect(request, share=proof.share)


@login_required
@require_POST
def demo_clock(request, group_id: int):
    member = get_membership_or_404(request.user, group_id)
    action = (request.POST.get("action") or "").strip()
    try:
        if action in {"10m", "1d"}:
            new_now, summary = advance_demo_clock(
                group=member.group,
                actor_user=request.user,
                step=action,
            )
            stamp = f"{new_now.day} {new_now.strftime('%b %Y, %H:%M')} IST"
            if summary.total_sent:
                django_messages.success(
                    request,
                    f"Simulated clock set to {stamp}. Delivered {summary.total_sent} simulated reminder(s).",
                )
            else:
                django_messages.info(
                    request,
                    f"Simulated clock set to {stamp}. No new reminders due.",
                )
        elif action == "reset":
            live_now = reset_demo_clock(group=member.group, actor_user=request.user)
            stamp = f"{live_now.day} {live_now.strftime('%b %Y, %H:%M')} IST"
            django_messages.info(request, f"Demo clock reset to live time ({stamp}).")
        else:
            return HttpResponseBadRequest("Invalid demo clock action.", content_type="text/plain")
    except NotDemoOrganiser as exc:
        return HttpResponseForbidden(str(exc), content_type="text/plain")
    except DemoClockError as exc:
        return HttpResponseBadRequest(str(exc), content_type="text/plain")
    return redirect("expenses:dashboard", group_id=member.group_id)


@login_required
@require_POST
def share_remind(request, group_id: int, share_id: int):
    member = get_membership_or_404(request.user, group_id)
    share = get_object_or_404(
        ExpenseShare.objects.select_related("expense__group", "expense__payer", "member"),
        pk=share_id,
        expense__group=member.group,
    )
    if share.expense.payer_id != member.pk:
        return HttpResponseForbidden("Only the expense payer can send a reminder.", content_type="text/plain")

    try:
        send_manual_reminder(share=share, actor=member)
    except NotExpensePayer as exc:
        return HttpResponseForbidden(str(exc), content_type="text/plain")
    except InvalidExpenseState as exc:
        django_messages.error(request, str(exc))
    else:
        django_messages.success(
            request,
            f"Reminder sent to {share.member.display_name} in direct chat.",
        )

    next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect("expenses:dashboard", group_id=member.group_id)


def _safe_redirect_back(request, fallback_url: str):
    next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect(fallback_url)


@login_required
@require_POST
def proposal_ask_consent(request, group_id: int, proposal_id: int):
    member = get_membership_or_404(request.user, group_id)
    proposal = get_object_or_404(ExpenseProposal, pk=proposal_id, group=member.group)
    if proposal.payer_id != member.pk:
        return HttpResponseForbidden("Only the proposal creator can ask splitters.", content_type="text/plain")
    raw_mins = (request.POST.get("response_minutes") or "15").strip()
    try:
        response_minutes = int(raw_mins)
    except ValueError:
        response_minutes = 15
    qr_file = request.FILES.get("qr_image")
    try:
        start_proposal_consent(
            proposal=proposal,
            actor=member,
            response_minutes=response_minutes,
            qr_file=qr_file,
        )
    except (InvalidExpense, InvalidExpenseState, InvalidUpload) as exc:
        django_messages.error(request, str(exc))
    else:
        django_messages.success(
            request,
            f"Sent Yes/No confirmation checks to splitters for {proposal.title}.",
        )
    return _safe_redirect_back(request, reverse("chat:pilot_thread"))


@login_required
@require_POST
def proposal_confirm_direct(request, group_id: int, proposal_id: int):
    member = get_membership_or_404(request.user, group_id)
    proposal = get_object_or_404(ExpenseProposal, pk=proposal_id, group=member.group)
    if proposal.payer_id != member.pk:
        return HttpResponseForbidden("Only the proposal creator can confirm this expense.", content_type="text/plain")
    qr_file = request.FILES.get("qr_image")
    try:
        finalize_proposal(proposal=proposal, actor=member, direct_confirm=True, qr_file=qr_file)
    except (InvalidExpense, InvalidExpenseState, InvalidSplit, InvalidUpload) as exc:
        django_messages.error(request, str(exc))
    else:
        django_messages.success(request, f"Created expense and sent payment requests for {proposal.title}.")
    return _safe_redirect_back(request, reverse("chat:pilot_thread"))


@login_required
@require_POST
def proposal_finalize(request, group_id: int, proposal_id: int):
    member = get_membership_or_404(request.user, group_id)
    proposal = get_object_or_404(ExpenseProposal, pk=proposal_id, group=member.group)
    if proposal.payer_id != member.pk:
        return HttpResponseForbidden("Only the proposal creator can finalize this split.", content_type="text/plain")
    try:
        expense = finalize_proposal(proposal=proposal, actor=member, direct_confirm=False)
    except (InvalidExpense, InvalidExpenseState, InvalidSplit) as exc:
        django_messages.error(request, str(exc))
    else:
        if expense is not None:
            django_messages.success(request, f"Finalized {expense.title} and sent payment requests.")
        else:
            django_messages.info(request, f"Everyone opted out of {proposal.title}; no payment requests sent.")
    return _safe_redirect_back(request, reverse("chat:pilot_thread"))


@login_required
@require_POST
def proposal_cancel(request, group_id: int, proposal_id: int):
    member = get_membership_or_404(request.user, group_id)
    proposal = get_object_or_404(ExpenseProposal, pk=proposal_id, group=member.group)
    if proposal.payer_id != member.pk:
        return HttpResponseForbidden("Only the proposal creator can cancel this proposal.", content_type="text/plain")
    try:
        cancel_proposal(proposal=proposal, actor=member)
    except (InvalidExpenseState, NotExpensePayer) as exc:
        django_messages.error(request, str(exc))
    else:
        django_messages.info(request, f"Cancelled proposal for {proposal.title}.")
    return _safe_redirect_back(request, reverse("chat:pilot_thread"))


@login_required
@require_POST
def proposal_respond(request, group_id: int, proposal_id: int):
    member = get_membership_or_404(request.user, group_id)
    proposal = get_object_or_404(ExpenseProposal, pk=proposal_id, group=member.group)
    decision = (request.POST.get("decision") or "").strip().lower()
    try:
        respond_to_proposal(proposal_id=proposal.pk, actor=member, decision=decision)
    except NotProposalParticipant as exc:
        return HttpResponseForbidden(str(exc), content_type="text/plain")
    except (InvalidExpense, InvalidExpenseState) as exc:
        django_messages.error(request, str(exc))
    else:
        if decision == "yes":
            django_messages.success(request, f"Confirmed participation in {proposal.title}.")
        else:
            django_messages.info(request, f"Opted out of {proposal.title}.")
    return _safe_redirect_back(request, reverse("chat:chat_list"))


@login_required
@require_POST
def payment_preference_update(request, group_id: int):
    member = get_membership_or_404(request.user, group_id)
    method = (request.POST.get("preferred_payment_method") or "").strip()
    try:
        set_preferred_payment_method(member=member, method=method)
    except Exception as exc:
        django_messages.error(request, str(exc))
    else:
        django_messages.success(request, "Saved your preferred payment method for this group.")
    return _safe_redirect_back(request, reverse("expenses:dashboard", args=[member.group_id]))
