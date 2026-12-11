from django.contrib import admin
from django.http import HttpRequest

from .models import AgentRunLog


@admin.register(AgentRunLog)
class AgentRunLogAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "intent", "status", "backend", "created_at")
    list_filter = ("status", "intent", "backend")
    readonly_fields = ("user", "conversation", "source_message", "intent", "status", "backend", "created_at")

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: AgentRunLog | None = None) -> bool:
        return False
