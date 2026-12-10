from django.urls import path

from . import views

app_name = "chat"
urlpatterns = [
    path("groups/", views.group_list, name="group_list"),
    path("groups/new/", views.group_new, name="group_new"),
    path("groups/<int:group_id>/", views.group_detail, name="group_detail"),
    path("groups/<int:group_id>/messages/", views.messages, name="messages"),
    path("groups/<int:group_id>/pilot/", views.pilot_inbox_view, name="pilot_inbox"),
    path("groups/<int:group_id>/pilot/messages/", views.pilot_messages, name="pilot_messages"),
    path(
        "groups/<int:group_id>/pilot/messages/<int:message_id>/attachment/",
        views.pilot_attachment,
        name="pilot_attachment",
    ),
    path("groups/<int:group_id>/upi/", views.update_upi, name="update_upi"),
    path("join/<str:token>/", views.join, name="join"),
]
