from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from chat.selectors import get_membership_or_404
from .clock import today as group_today
from .forms import ExpenseRequestForm
from .selectors import build_dashboard_summary, get_expense_for_group_or_404
from .services import InvalidExpense, InvalidExpenseState, NotExpensePayer, cancel_expense, create_expense
from .splits import InvalidSplit
from .uploads import InvalidUpload

CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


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
            "group_today": group_today(member.group),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def expense_new(request, group_id: int):
    member = get_membership_or_404(request.user, group_id)
    group = member.group
    has_other_members = group.memberships.exclude(pk=member.pk).exists()
    form = ExpenseRequestForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        group=group,
        payer=member,
    )
    if form.is_valid():
        try:
            create_expense(
                group=group,
                payer=member,
                title=form.cleaned_data["title"],
                total_paise=form.cleaned_data["total_paise"],
                deadline=form.cleaned_data["deadline"],
                participant_ids=form.cleaned_data["participants"],
                split_mode=form.cleaned_data["split_mode"],
                include_payer=bool(form.cleaned_data.get("include_payer")),
                payer_share_paise=form.cleaned_data.get("payer_share_paise"),
                custom_amounts=form.cleaned_data.get("custom_amounts"),
                qr_file=form.cleaned_data.get("qr_file"),
            )
        except (InvalidExpense, InvalidSplit, InvalidUpload) as exc:
            form.add_error(None, str(exc))
        else:
            return redirect("expenses:dashboard", group_id=group.pk)

    return render(
        request,
        "expenses/expense_form.html",
        {
            "group": group,
            "member": member,
            "form": form,
            "has_other_members": has_other_members,
        },
    )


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
    if not expense.qr_image:
        raise Http404("No QR image uploaded for this expense.")

    filename = expense.qr_image.name.lower()
    content_type = "application/octet-stream"
    for suffix, mime in CONTENT_TYPES.items():
        if filename.endswith(suffix):
            content_type = mime
            break

    try:
        with expense.qr_image.open("rb") as file_handle:
            data = file_handle.read()
    except (FileNotFoundError, OSError, ValueError) as exc:
        raise Http404("QR image file is unavailable.") from exc

    response = HttpResponse(data, content_type=content_type)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
