from django.conf import settings
from django.db import models


class AgentRunLog(models.Model):
    class Status(models.TextChoices):
        PROPOSED = "proposed", "Proposed"
        CLARIFY = "clarify", "Clarify"
        ACTED = "acted", "Acted"
        FAILED = "failed", "Failed"
        RATE_LIMITED = "rate_limited", "Rate limited"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="agent_runs",
        on_delete=models.CASCADE,
    )
    conversation = models.ForeignKey(
        "chat.Conversation",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="agent_runs",
    )
    source_message = models.ForeignKey(
        "chat.Message",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="agent_runs",
    )
    intent = models.CharField(max_length=32, blank=True, default="")
    status = models.CharField(max_length=20, choices=Status, default=Status.PROPOSED)
    backend = models.CharField(max_length=32, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["user", "-created_at"], name="agent_run_user_created_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=["proposed", "clarify", "acted", "failed", "rate_limited"]),
                name="agent_run_valid_status",
            ),
        ]

    def __str__(self) -> str:
        return f"AgentRun #{self.pk} ({self.intent or 'unknown'}: {self.status})"
