from django.db import models
from django.db.models import Q


class WebhookEvent(models.Model):
    """Stores verified payment provider webhooks for idempotent processing."""

    provider_event_id = models.CharField(max_length=100, unique=True)
    event_type = models.CharField(max_length=100, db_index=True)
    payload = models.JSONField()
    received_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-received_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=~Q(provider_event_id=""),
                name="payments_webhookevent_nonempty_event_id",
            ),
            models.CheckConstraint(
                condition=~Q(event_type=""),
                name="payments_webhookevent_nonempty_event_type",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.event_type} ({self.provider_event_id})"
