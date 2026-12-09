from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods

from .forms import GroupForm, JoinForm
from .models import Group
from .selectors import get_membership_or_404, groups_for_user, messages_after, recent_messages
from .services import DisplayNameTaken, GroupFull, InvalidMessage, create_group, join_group, post_message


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
    member = get_membership_or_404(request.user, group_id)
    group = member.group
    invite_path = reverse("chat:join", args=[group.invite_token])
    return render(request, "chat/group_detail.html", {
        "group": group, "member": member, "members": group.memberships.order_by("pk"),
        "invite_url": request.build_absolute_uri(invite_path),
        "chat_messages": recent_messages(group),
    })


@login_required
@require_http_methods(["GET", "POST"])
def messages(request, group_id):
    member = get_membership_or_404(request.user, group_id)
    if request.method == "POST":
        try:
            post_message(group=member.group, author=member, text=request.POST.get("text", ""))
        except InvalidMessage as exc:
            return HttpResponseBadRequest(str(exc), content_type="text/plain")
        return HttpResponse(status=204, headers={"HX-Trigger": "message-sent"})
    try:
        after_id = max(0, int(request.GET.get("after", "0")))
    except ValueError:
        after_id = 0
    new_messages = list(messages_after(member.group, after_id))
    if not new_messages:
        return HttpResponse(status=204)
    return render(request, "chat/_message_list.html", {
        "chat_messages": new_messages, "group": member.group, "member": member,
    })
