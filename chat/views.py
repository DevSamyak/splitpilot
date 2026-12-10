from django.contrib import messages as django_messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from accounts.models import User
from accounts.services import regenerate_connect_token
from expenses.models import Expense, ExpenseShare
from expenses.selectors import attach_conversation_cards, attach_pilot_cards, pilot_summary_for_user
from .forms import GroupForm, JoinForm, UpiIdForm
from .models import Conversation, Group, Message
from .selectors import (
    annotate_thread_messages,
    chat_summary_for_user,
    conversation_for_user_or_404,
    conversations_for_user,
    direct_conversation_peer,
    direct_peer_read_and_subtitle,
    display_names_for_conversation,
    get_membership_or_404,
    group_conversation_or_404,
    group_messages,
    groups_for_user,
    messages as conversation_messages,
    messages_after as conversation_messages_after,
    people_for_user,
)
from .services import (
    DirectChatRateLimit,
    DisplayNameTaken,
    GroupFull,
    InvalidConversation,
    InvalidMessage,
    InvalidUpiId,
    NoSharedGroup,
    OwnConnectToken,
    create_group,
    get_or_create_pilot_conversation,
    join_group,
    mark_conversation_read,
    open_direct_chat_via_token,
    open_direct_chat_with_groupmate,
    post_conversation_message,
    update_upi_id,
)
from .uploads import serve_private_image


def _group_shell_context(request, member, conv, **extra):
    group = member.group
    members = list(group.memberships.order_by("pk"))
    invite_path = reverse("chat:join", args=[group.invite_token])
    context = {
        "group": group,
        "member": member,
        "members": members,
        "conversation": conv,
        "display_names": {m.user_id: m.display_name for m in members},
        "invite_url": request.build_absolute_uri(invite_path),
        "upi_form": UpiIdForm(initial={"upi_id": member.upi_id}),
    }
    context.update(extra)
    return context


def _parse_after_id(request) -> int:
    try:
        return max(0, int(request.GET.get("after", "0")))
    except ValueError:
        return 0


def _authorize_message_attachment(user: User, message: Message) -> None:
    payload = message.payload if isinstance(message.payload, dict) else {}
    share_id = payload.get("share_id")
    if isinstance(share_id, int) and not isinstance(share_id, bool):
        allowed = (
            ExpenseShare.objects.filter(pk=share_id)
            .filter(Q(member__user=user) | Q(expense__payer__user=user))
            .exists()
        )
        if not allowed:
            raise Http404("No attachment available for this message.")
        return

    expense_id = payload.get("expense_id")
    if isinstance(expense_id, int) and not isinstance(expense_id, bool):
        allowed = (
            Expense.objects.filter(pk=expense_id)
            .filter(Q(payer__user=user) | Q(shares__member__user=user))
            .exists()
        )
        if not allowed:
            raise Http404("No attachment available for this message.")


@login_required
@require_GET
def chat_list(request):
    summaries = conversations_for_user(request.user)
    pilot_item = next(
        (item for item in summaries if item.conversation.kind == Conversation.Kind.PILOT),
        None,
    )
    chat_items = [item for item in summaries if item.conversation.kind != Conversation.Kind.PILOT]
    connect_url = request.build_absolute_uri(
        reverse("chat:connect_link", args=[request.user.connect_token])
    )
    return render(
        request,
        "chat/chat_list.html",
        {
            "chat_items": chat_items,
            "pilot_item": pilot_item,
            "connect_url": connect_url,
            "active_nav": "chats",
            "hide_mobile_tabs": False,
            "show_mobile_sidebar": True,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def new_chat(request):
    if request.method == "POST":
        raw_user_id = request.POST.get("user_id", "").strip()
        try:
            target_user_id = int(raw_user_id)
        except ValueError:
            return HttpResponseBadRequest("Choose a valid person to message.", content_type="text/plain")
        try:
            conv = open_direct_chat_with_groupmate(actor=request.user, target_user_id=target_user_id)
        except NoSharedGroup as exc:
            raise Http404(str(exc)) from exc
        except InvalidConversation as exc:
            return HttpResponseBadRequest(str(exc), content_type="text/plain")
        return redirect("chat:chat_detail", conversation_id=conv.pk)

    return render(
        request,
        "chat/new_chat.html",
        {
            "people": people_for_user(request.user),
            "active_nav": "chats",
            "hide_mobile_tabs": False,
        },
    )


@login_required
@require_GET
def chat_summary(request):
    return JsonResponse(chat_summary_for_user(request.user))


@login_required
@require_GET
def chat_detail(request, conversation_id: int):
    conv = conversation_for_user_or_404(request.user, conversation_id)
    if conv.kind == Conversation.Kind.PILOT:
        return redirect("chat:pilot_thread")

    chat_messages = conversation_messages(conv)
    if chat_messages:
        mark_conversation_read(conversation=conv, user=request.user, up_to_id=chat_messages[-1].pk)
    attach_conversation_cards(viewer=request.user, conversation=conv, messages=chat_messages)

    peer = direct_conversation_peer(conv, request.user)
    peer_last_read_id, peer_subtitle = direct_peer_read_and_subtitle(conv, request.user)
    annotate_thread_messages(
        chat_messages,
        viewer_id=request.user.pk,
        peer_last_read_id=peer_last_read_id,
        is_direct=(conv.kind == Conversation.Kind.DIRECT),
    )
    display_names = display_names_for_conversation(conv)
    if conv.kind == Conversation.Kind.GROUP and conv.group:
        chat_title = conv.group.name
    elif peer:
        chat_title = peer.first_name or peer.username
    else:
        chat_title = "Direct chat"
    return render(
        request,
        "chat/conversation_detail.html",
        {
            "conversation": conv,
            "chat_messages": chat_messages,
            "peer": peer,
            "peer_subtitle": peer_subtitle,
            "peer_last_read_id": peer_last_read_id,
            "chat_title": chat_title,
            "display_names": display_names,
            "group": conv.group,
            "active_nav": "chats",
            "active_conv_id": conv.pk,
            "hide_mobile_tabs": True,
            "active_expenses_url": (
                reverse("expenses:dashboard", args=[conv.group_id]) if conv.group_id else ""
            ),
        },
    )


@login_required
@require_GET
def chat_messages(request, conversation_id: int):
    conv = conversation_for_user_or_404(request.user, conversation_id)
    after_id = _parse_after_id(request)
    new_messages = list(conversation_messages_after(conv, after_id))
    if not new_messages:
        return HttpResponse(status=204)
    mark_conversation_read(conversation=conv, user=request.user, up_to_id=new_messages[-1].pk)
    attach_conversation_cards(viewer=request.user, conversation=conv, messages=new_messages)
    peer_last_read_id, _ = direct_peer_read_and_subtitle(conv, request.user)
    annotate_thread_messages(
        new_messages,
        viewer_id=request.user.pk,
        peer_last_read_id=peer_last_read_id,
        is_direct=(conv.kind == Conversation.Kind.DIRECT),
    )
    return render(
        request,
        "chat/_message_list.html",
        {
            "conversation": conv,
            "chat_messages": new_messages,
            "display_names": display_names_for_conversation(conv),
            "group": conv.group,
            "is_poll_append": True,
        },
    )


@login_required
@require_POST
def chat_send(request, conversation_id: int):
    conv = conversation_for_user_or_404(request.user, conversation_id)
    if conv.kind == Conversation.Kind.PILOT:
        return HttpResponseBadRequest(
            "You cannot send messages in your Pilot history thread.",
            content_type="text/plain",
        )
    try:
        sent = post_conversation_message(
            conversation=conv,
            sender=request.user,
            text=request.POST.get("text", ""),
        )
    except InvalidMessage as exc:
        return HttpResponseBadRequest(str(exc), content_type="text/plain")
    mark_conversation_read(conversation=conv, user=request.user, up_to_id=sent.pk)
    return HttpResponse(status=204, headers={"HX-Trigger": "message-sent"})


@login_required
@require_GET
def chat_attachment(request, conversation_id: int, message_id: int):
    conv = conversation_for_user_or_404(request.user, conversation_id)
    message = get_object_or_404(Message, pk=message_id, conversation=conv)
    _authorize_message_attachment(request.user, message)
    return serve_private_image(message.attachment, "No attachment available for this message.")


@login_required
@require_GET
def connect_link(request, token: str):
    target = get_object_or_404(User, connect_token=token)
    try:
        conv, _created = open_direct_chat_via_token(actor=request.user, target=target)
    except OwnConnectToken as exc:
        django_messages.info(request, str(exc))
        return redirect("chat:chat_list")
    except DirectChatRateLimit as exc:
        return HttpResponse(str(exc), status=429, content_type="text/plain")
    return redirect("chat:chat_detail", conversation_id=conv.pk)


@login_required
@require_http_methods(["GET", "POST"])
def my_chat_link(request):
    if request.method == "POST":
        regenerate_connect_token(user=request.user)
        django_messages.success(
            request,
            "Your personal chat link was regenerated. The old link no longer works.",
        )
        next_url = request.POST.get("next", "")
        if next_url and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            return redirect(next_url)
        return redirect("chat:my_chat_link")

    connect_url = request.build_absolute_uri(
        reverse("chat:connect_link", args=[request.user.connect_token])
    )
    return render(
        request,
        "chat/my_chat_link.html",
        {
            "connect_url": connect_url,
            "active_nav": "me",
            "hide_mobile_tabs": False,
        },
    )


@login_required
@require_GET
def pilot_thread(request):
    conv = get_or_create_pilot_conversation(user=request.user)
    pilot_msgs = conversation_messages(conv)
    if pilot_msgs:
        mark_conversation_read(conversation=conv, user=request.user, up_to_id=pilot_msgs[-1].pk)
    annotate_thread_messages(pilot_msgs, viewer_id=request.user.pk)
    attach_pilot_cards(viewer=request.user, messages=pilot_msgs)
    summary = pilot_summary_for_user(request.user)
    return render(
        request,
        "chat/pilot_thread.html",
        {
            "conversation": conv,
            "pilot_messages": pilot_msgs,
            "display_names": {request.user.pk: request.user.first_name or request.user.username},
            "summary": summary,
            "active_nav": "pilot",
            "active_conv_id": conv.pk,
            "hide_mobile_tabs": False,
        },
    )


@login_required
@require_GET
def pilot_messages(request):
    conv = get_or_create_pilot_conversation(user=request.user)
    after_id = _parse_after_id(request)
    new_messages = list(conversation_messages_after(conv, after_id))
    if not new_messages:
        return HttpResponse(status=204)
    mark_conversation_read(conversation=conv, user=request.user, up_to_id=new_messages[-1].pk)
    annotate_thread_messages(new_messages, viewer_id=request.user.pk)
    attach_pilot_cards(viewer=request.user, messages=new_messages)
    return render(
        request,
        "chat/_message_list.html",
        {
            "conversation": conv,
            "chat_messages": new_messages,
            "display_names": {request.user.pk: request.user.first_name or request.user.username},
            "is_poll_append": True,
        },
    )


@login_required
@require_GET
def pilot_redirect(request, group_id: int):
    get_membership_or_404(request.user, group_id)
    return redirect("chat:pilot_thread")


@login_required
@require_GET
def group_list(request):
    return render(
        request,
        "chat/group_list.html",
        {
            "groups": groups_for_user(request.user),
            "active_nav": "groups",
            "hide_mobile_tabs": False,
        },
    )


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
    return render(
        request,
        "chat/group_form.html",
        {"form": form, "active_nav": "groups", "hide_mobile_tabs": False},
    )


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
    return render(
        request,
        "chat/join.html",
        {"form": form, "group": group, "member_count": group.memberships.count()},
    )


@login_required
@require_GET
def group_detail(request, group_id):
    member, conv = group_conversation_or_404(request.user, group_id)
    chat_messages = conversation_messages(conv)
    if chat_messages:
        mark_conversation_read(conversation=conv, user=request.user, up_to_id=chat_messages[-1].pk)
    annotate_thread_messages(chat_messages, viewer_id=request.user.pk)
    context = _group_shell_context(
        request,
        member,
        conv,
        chat_messages=chat_messages,
        active_tab="chat",
        active_nav="chats",
        active_conv_id=conv.pk,
        hide_mobile_tabs=True,
        active_expenses_url=reverse("expenses:dashboard", args=[group_id]),
    )
    return render(request, "chat/group_detail.html", context)


@login_required
@require_POST
def update_upi(request, group_id):
    member, conv = group_conversation_or_404(request.user, group_id)
    form = UpiIdForm(request.POST)
    if form.is_valid():
        try:
            updated = update_upi_id(member=member, upi_id=form.cleaned_data["upi_id"])
        except InvalidUpiId as exc:
            form.add_error("upi_id", str(exc))
        else:
            if request.headers.get("HX-Request"):
                return render(
                    request,
                    "chat/_upi_form.html",
                    {
                        "group": updated.group,
                        "upi_form": UpiIdForm(initial={"upi_id": updated.upi_id}),
                        "upi_saved": True,
                    },
                )
            return redirect("chat:group_detail", group_id=member.group_id)
    if request.headers.get("HX-Request"):
        return render(
            request,
            "chat/_upi_form.html",
            {
                "group": member.group,
                "upi_form": form,
                "upi_saved": False,
            },
        )
    error_msgs = list(group_messages(member.group))
    annotate_thread_messages(error_msgs, viewer_id=request.user.pk)
    context = _group_shell_context(
        request,
        member,
        conv,
        chat_messages=error_msgs,
        upi_form=form,
        open_members_dialog=True,
        active_tab="chat",
        active_nav="chats",
        active_conv_id=conv.pk,
        hide_mobile_tabs=True,
        active_expenses_url=reverse("expenses:dashboard", args=[group_id]),
    )
    return render(request, "chat/group_detail.html", context)


@login_required
@require_http_methods(["GET", "POST"])
def messages(request, group_id):
    member, conv = group_conversation_or_404(request.user, group_id)
    if request.method == "POST":
        try:
            sent = post_conversation_message(
                conversation=conv,
                sender=request.user,
                text=request.POST.get("text", ""),
            )
        except InvalidMessage as exc:
            return HttpResponseBadRequest(str(exc), content_type="text/plain")
        mark_conversation_read(conversation=conv, user=request.user, up_to_id=sent.pk)
        return HttpResponse(status=204, headers={"HX-Trigger": "message-sent"})
    after_id = _parse_after_id(request)
    new_messages = list(conversation_messages_after(conv, after_id))
    if not new_messages:
        return HttpResponse(status=204)
    mark_conversation_read(conversation=conv, user=request.user, up_to_id=new_messages[-1].pk)
    annotate_thread_messages(new_messages, viewer_id=request.user.pk)
    display_names = {
        m.user_id: m.display_name
        for m in member.group.memberships.only("user_id", "display_name")
    }
    return render(
        request,
        "chat/_message_list.html",
        {
            "chat_messages": new_messages,
            "conversation": conv,
            "display_names": display_names,
            "group": member.group,
            "member": member,
            "is_poll_append": True,
        },
    )
