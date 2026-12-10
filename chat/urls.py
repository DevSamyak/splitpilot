from django.urls import path

from . import views

app_name = "chat"
urlpatterns = [
    path("chats/", views.chat_list, name="chat_list"),
    path("chats/new/", views.new_chat, name="new_chat"),
    path("chats/summary/", views.chat_summary, name="chat_summary"),
    path("chats/<int:conversation_id>/", views.chat_detail, name="chat_detail"),
    path("chats/<int:conversation_id>/messages/", views.chat_messages, name="chat_messages"),
    path("chats/<int:conversation_id>/send/", views.chat_send, name="chat_send"),
    path(
        "chats/<int:conversation_id>/messages/<int:message_id>/attachment/",
        views.chat_attachment,
        name="chat_attachment",
    ),
    path("c/<str:token>/", views.connect_link, name="connect_link"),
    path("me/chat-link/", views.my_chat_link, name="my_chat_link"),
    path("pilot/", views.pilot_thread, name="pilot_thread"),
    path("pilot/messages/", views.pilot_messages, name="pilot_messages"),
    path("groups/", views.group_list, name="group_list"),
    path("groups/new/", views.group_new, name="group_new"),
    path("groups/<int:group_id>/", views.group_detail, name="group_detail"),
    path("groups/<int:group_id>/messages/", views.messages, name="messages"),
    path("groups/<int:group_id>/pilot/", views.pilot_redirect, name="pilot_inbox"),
    path("groups/<int:group_id>/upi/", views.update_upi, name="update_upi"),
    path("join/<str:token>/", views.join, name="join"),
]
