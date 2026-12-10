import uuid

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from chat.selectors import get_membership_or_404
from chat.uploads import serve_private_image
from .clock import ist_timezone, now as group_now, today as group_today
from .forms import ExpenseRequestForm, format_paise_input
from .models import ExpenseDraft
from .selectors import build_dashboard_summary, build_draft_preview, get_expense_for_group_or_404, get_payer_draft_or_404
from .services import (
    InvalidExpense,
    InvalidExpenseState,
    NotExpensePayer,
    cancel_expense,
    confirm_expense_draft,
    create_expense_draft,
)
from .splits import InvalidSplit
from .uploads import InvalidUpload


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
