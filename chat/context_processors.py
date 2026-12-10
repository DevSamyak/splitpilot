from django.urls import reverse

from .models import Conversation
from .selectors import conversations_for_user


def shell_context(request):
    """Provide persistent sidebar conversations & unread counts on authenticated full-page renders."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {}
    if request.headers.get("HX-Request"):
        return {}

    summaries = conversations_for_user(user)
    pilot_item = next(
        (item for item in summaries if item.conversation.kind == Conversation.Kind.PILOT),
        None,
    )
    chat_items = [item for item in summaries if item.conversation.kind != Conversation.Kind.PILOT]
    unread_total = sum(item.unread_count for item in summaries)
    connect_url = request.build_absolute_uri(reverse("chat:connect_link", args=[user.connect_token]))

    return {
        "shell_chat_items": chat_items,
        "shell_pilot_item": pilot_item,
        "shell_unread_total": unread_total,
        "shell_connect_url": connect_url,
    }
