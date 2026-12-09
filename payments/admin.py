from django.contrib import admin
from django.http import HttpRequest

from payments.models import WebhookEvent


@admin.register(WebhookEvent)
class WebhookEventAdmin(admin.ModelAdmin):
    """Read-only admin view for inspecting captured Razorpay webhook deliveries."""

    list_display = ("provider_event_id", "event_type", "received_at", "processed_at")
    list_filter = ("event_type",)
    search_fields = ("provider_event_id", "event_type")
    readonly_fields = (
        "provider_event_id",
        "event_type",
        "payload",
        "received_at",
        "processed_at",
    )

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: WebhookEvent | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: WebhookEvent | None = None) -> bool:
        return False
