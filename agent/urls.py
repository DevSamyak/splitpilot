from django.urls import path

from . import views

app_name = "agent"
urlpatterns = [
    path("chats/<int:conversation_id>/voice/", views.chat_voice_command, name="chat_voice_command"),
    path("pilot/ask/", views.pilot_ask, name="pilot_ask"),
    path("pilot/voice/", views.pilot_voice_command, name="pilot_voice_command"),
]
