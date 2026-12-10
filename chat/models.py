import secrets
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.functions import Lower


def pilot_attachment_upload_to(instance: "Message", filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "png"
    if ext not in {"png", "jpg", "webp"}:
        ext = "png"
    return f"pilot/group_{instance.group_id}/{uuid.uuid4().hex}.{ext}"


class Group(models.Model):
    class PaymentMode(models.TextChoices):
        DEMO = "demo", "Demo"
        REAL = "real", "Real"

    name = models.CharField(max_length=100)
    invite_token = models.CharField(max_length=64, unique=True, default=secrets.token_urlsafe, editable=False)
    payment_mode = models.CharField(max_length=4, choices=PaymentMode, default=PaymentMode.DEMO)
    simulated_today = models.DateField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(payment_mode__in=["demo", "real"]), name="valid_group_payment_mode"),
            models.CheckConstraint(
                condition=models.Q(payment_mode="demo") | models.Q(simulated_today__isnull=True),
                name="valid_group_simulated_today",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.payment_mode != self.PaymentMode.DEMO and self.simulated_today is not None:
            raise ValidationError({"simulated_today": "Only demo groups can simulate time."})


class Membership(models.Model):
    group = models.ForeignKey(Group, related_name="memberships", on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    display_name = models.CharField(max_length=30)
    upi_id = models.CharField(max_length=100, blank=True)
    pilot_last_seen_id = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["group", "user"], name="one_membership_per_group_user"),
            models.UniqueConstraint("group", Lower("display_name"), name="unique_group_chat_name"),
        ]


class ActivityLog(models.Model):
    group = models.ForeignKey(Group, on_delete=models.CASCADE)
    actor = models.ForeignKey(Membership, null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=50)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class Message(models.Model):
    class Kind(models.TextChoices):
        TEXT = "text", "Text"
        PILOT = "pilot", "Pilot"
        EXPENSE_CARD = "expense_card", "Expense card"
        PAYMENT_REQUEST = "payment_request", "Payment request"
        REMINDER = "reminder", "Reminder"
        PROOF_RESULT = "proof_result", "Proof result"

    group = models.ForeignKey(Group, on_delete=models.CASCADE)
    author = models.ForeignKey(Membership, null=True, blank=True, on_delete=models.PROTECT)
    recipient = models.ForeignKey(
        Membership,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="pilot_messages",
    )
    kind = models.CharField(max_length=20, choices=Kind, default=Kind.TEXT)
    payload = models.JSONField(default=dict, blank=True)
    attachment = models.ImageField(upload_to=pilot_attachment_upload_to, null=True, blank=True)
    text = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["group", "id"], name="chat_message_group_id_idx"),
            models.Index(fields=["group", "recipient", "id"], name="chat_msg_recip_id_idx"),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(text__regex=r"[^[:space:]]"), name="chat_message_has_text"),
            models.CheckConstraint(
                condition=models.Q(author__isnull=False) | models.Q(recipient__isnull=False),
                name="chat_msg_author_or_recipient",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    kind__in=["text", "pilot", "expense_card", "payment_request", "reminder", "proof_result"]
                ),
                name="chat_msg_valid_kind",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.author_id is None and self.recipient_id is None:
            raise ValidationError("Pilot messages must target a specific group member.")
        if self.author_id and self.group_id and self.author.group_id != self.group_id:
            raise ValidationError({"author": "Message author must belong to this group."})
        if self.recipient_id and self.group_id and self.recipient.group_id != self.group_id:
            raise ValidationError({"recipient": "Message recipient must belong to this group."})
