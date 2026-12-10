from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from expenses.selectors import attach_pilot_cards
from .forms import GroupForm, JoinForm, UpiIdForm
from .models import Group, Message
from .selectors import (
    get_membership_or_404,
    group_conversation_or_404,
    group_messages,
    groups_for_user,
    messages as conversation_messages,
    messages_after as conversation_messages_after,
    pilot_inbox,
    pilot_inbox_after,
    pilot_unread_count,
)
from .services import (
    DisplayNameTaken,
    GroupFull,
    InvalidMessage,
    InvalidUpiId,
    create_group,
    join_group,
    mark_pilot_inbox_seen,
    post_conversation_message,
    update_upi_id,
)
from .uploads import serve_private_image


def _group_shell_context(request, member, **extra):
    group = member.group
    invite_path = reverse("chat:join", args=[group.invite_token])
    context = {
        "group": group,
        "member": member,
        "members": group.memberships.order_by("pk"),
        "invite_url": request.build_absolute_uri(invite_path),
        "upi_form": UpiIdForm(initial={"upi_id": member.upi_id}),
        "pilot_unread": pilot_unread_count(member),
    }
    context.update(extra)
    return context


@login_required
@require_GET
def group_list(request):
    return render(request, "chat/group_list.html", {"groups": groups_for_user(request.user)})


@login_required
@require_http_methods(["GET", "POST"])
def group_new(request):
    form = GroupForm(
        request.POST if request.method == "POST" else None,
        initial={"display_name": request.user.first_name},
    )
    if form.is_valid():
        group = create_group(user=request.user, **form.cleaned_data)
        return redirect("chat:group_detail", group_id=group.pk)
    return render(request, "chat/group_form.html", {"form": form})


@login_required
@require_http_methods(["GET", "POST"])
def join(request, token):
    group = get_object_or_404(Group, invite_token=token)
    form = JoinForm(
        request.POST if request.method == "POST" else None,
        initial={"display_name": request.user.first_name},
    )
    if form.is_valid():
        try:
            member = join_group(user=request.user, token=token, **form.cleaned_data)
        except GroupFull as exc:
            form.add_error(None, str(exc))
        except DisplayNameTaken as exc:
            form.add_error("display_name", str(exc))
        else:
            return redirect("chat:group_detail", group_id=member.group_id)
    return render(request, "chat/join.html", {"form": form, "group": group, "member_count": group.memberships.count()})


@login_required
@require_GET
def group_detail(request, group_id):
    member, conv = group_conversation_or_404(request.user, group_id)
    context = _group_shell_context(
        request,
        member,
        chat_messages=conversation_messages(conv),
        active_tab="chat",
    )
    return render(request, "chat/group_detail.html", context)


@login_required
@require_POST
def update_upi(request, group_id):
    member = get_membership_or_404(request.user, group_id)
    form = UpiIdForm(request.POST)
    if form.is_valid():
        try:
            updated = update_upi_id(member=member, upi_id=form.cleaned_data["upi_id"])
        except InvalidUpiId as exc:
            form.add_error("upi_id", str(exc))
        else:
            if request.headers.get("HX-Request"):
                return render(request, "chat/_upi_form.html", {
                    "group": updated.group,
                    "upi_form": UpiIdForm(initial={"upi_id": updated.upi_id}),
                    "upi_saved": True,
                })
            return redirect("chat:group_detail", group_id=member.group_id)
    if request.headers.get("HX-Request"):
        return render(request, "chat/_upi_form.html", {
            "group": member.group,
            "upi_form": form,
            "upi_saved": False,
        })
    context = _group_shell_context(
        request,
        member,
        chat_messages=group_messages(member.group),
        upi_form=form,
        open_members_dialog=True,
        active_tab="chat",
    )
    return render(request, "chat/group_detail.html", context)


def _parse_after_id(request) -> int:
    try:
        return max(0, int(request.GET.get("after", "0")))
    except ValueError:
        return 0


@login_required
@require_http_methods(["GET", "POST"])
def messages(request, group_id):
    member, conv = group_conversation_or_404(request.user, group_id)
    if request.method == "POST":
        try:
            post_conversation_message(
                conversation=conv,
                sender=request.user,
                text=request.POST.get("text", ""),
            )
        except InvalidMessage as exc:
            return HttpResponseBadRequest(str(exc), content_type="text/plain")
        return HttpResponse(status=204, headers={"HX-Trigger": "message-sent"})
    after_id = _parse_after_id(request)
    new_messages = list(conversation_messages_after(conv, after_id))
    if not new_messages:
        return HttpResponse(status=204)
    return render(request, "chat/_message_list.html", {
        "chat_messages": new_messages,
        "group": member.group,
        "member": member,
    })


@login_required
@require_GET
def pilot_inbox_view(request, group_id):
    member = get_membership_or_404(request.user, group_id)
    inbox_messages = pilot_inbox(member)
    if inbox_messages:
        member.pilot_last_seen_id = mark_pilot_inbox_seen(member=member, up_to_id=inbox_messages[-1].pk)
    attach_pilot_cards(member, inbox_messages)
    context = _group_shell_context(
        request,
        member,
        pilot_messages=inbox_messages,
        active_tab="pilot",
    )
    return render(request, "chat/pilot_inbox.html", context)


@login_required
@require_GET
def pilot_messages(request, group_id):
    member = get_membership_or_404(request.user, group_id)
    after_id = _parse_after_id(request)
    new_messages = list(pilot_inbox_after(member, after_id))
    if not new_messages:
        return HttpResponse(status=204)
    mark_pilot_inbox_seen(member=member, up_to_id=new_messages[-1].pk)
    attach_pilot_cards(member, new_messages)
    return render(request, "chat/_pilot_message_list.html", {
        "pilot_messages": new_messages,
        "group": member.group,
        "member": member,
    })


@login_required
@require_GET
def pilot_attachment(request, group_id: int, message_id: int):
    member = get_membership_or_404(request.user, group_id)
    message = get_object_or_404(
        Message,
        pk=message_id,
        group_id=member.group_id,
        recipient=member,
    )
    return serve_private_image(message.attachment, "No attachment available for this Pilot message.")
