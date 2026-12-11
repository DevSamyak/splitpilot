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
    bucket = f"group_{instance.group_id}" if instance.group_id else f"conv_{instance.conversation_id or 'pending'}"
    return f"pilot/{bucket}/{uuid.uuid4().hex}.{ext}"


class Group(models.Model):
    class PaymentMode(models.TextChoices):
        DEMO = "demo", "Demo"
        REAL = "real", "Real"

    name = models.CharField(max_length=100)
    invite_token = models.CharField(max_length=64, unique=True, default=secrets.token_urlsafe, editable=False)
    payment_mode = models.CharField(max_length=4, choices=PaymentMode, default=PaymentMode.DEMO)
    simulated_today = models.DateField(null=True, blank=True)
    simulated_now = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(payment_mode__in=["demo", "real"]), name="valid_group_payment_mode"),
            models.CheckConstraint(
                condition=models.Q(payment_mode="demo") | models.Q(simulated_today__isnull=True),
                name="valid_group_simulated_today",
            ),
            models.CheckConstraint(
                condition=models.Q(payment_mode="demo") | models.Q(simulated_now__isnull=True),
                name="valid_group_simulated_now",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.payment_mode != self.PaymentMode.DEMO and (
            self.simulated_today is not None or self.simulated_now is not None
        ):
            raise ValidationError({"simulated_now": "Only demo groups can simulate time."})


class Membership(models.Model):
    class PreferredPaymentMethod(models.TextChoices):
        NONE = "", "Ask me each time"
        RAZORPAY_DEMO = "razorpay_demo", "Razorpay (demo)"
        UPI_APP = "upi_app", "UPI app link"
        SCREENSHOT = "screenshot", "Screenshot proof"

    group = models.ForeignKey(Group, related_name="memberships", on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    display_name = models.CharField(max_length=30)
    upi_id = models.CharField(max_length=100, blank=True)
    preferred_payment_method = models.CharField(
        max_length=20,
        choices=PreferredPaymentMethod,
        blank=True,
        default="",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["group", "user"], name="one_membership_per_group_user"),
            models.UniqueConstraint("group", Lower("display_name"), name="unique_group_chat_name"),
            models.CheckConstraint(
                condition=models.Q(preferred_payment_method__in=["", "razorpay_demo", "upi_app", "screenshot"]),
                name="member_valid_preferred_payment_method",
            ),
        ]


class ActivityLog(models.Model):
    group = models.ForeignKey(Group, on_delete=models.CASCADE)
    actor = models.ForeignKey(Membership, null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=50)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class Conversation(models.Model):
    """Message container for one group, a two-user direct chat, or a user's Pilot thread."""

    class Kind(models.TextChoices):
        GROUP = "group", "Group"
        DIRECT = "direct", "Direct"
        PILOT = "pilot", "Pilot"

    kind = models.CharField(max_length=10, choices=Kind)
    group = models.ForeignKey(
        Group,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="conversations",
    )
    direct_key = models.CharField(max_length=64, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=["group", "direct", "pilot"]),
                name="chat_conv_valid_kind",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(kind="group", group__isnull=False, direct_key__isnull=True)
                    | (
                        models.Q(kind="direct", group__isnull=True, direct_key__isnull=False)
                        & ~models.Q(direct_key="")
                    )
                    | models.Q(kind="pilot", group__isnull=True, direct_key__isnull=True)
                ),
                name="chat_conv_kind_targets",
            ),
            models.UniqueConstraint(
                fields=["group"],
                condition=models.Q(group__isnull=False),
                name="chat_conv_unique_group",
            ),
            models.UniqueConstraint(
                fields=["direct_key"],
                condition=models.Q(direct_key__isnull=False),
                name="chat_conv_unique_direct_key",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.direct_key == "":
            self.direct_key = None
        if self.kind == self.Kind.GROUP:
            if not self.group_id or self.direct_key is not None:
                raise ValidationError("Group conversations require a group and no direct_key.")
        elif self.kind == self.Kind.DIRECT:
            if self.group_id is not None or not self.direct_key:
                raise ValidationError("Direct conversations require a direct_key and no group.")
        elif self.kind == self.Kind.PILOT:
            if self.group_id is not None or self.direct_key is not None:
                raise ValidationError("Pilot conversations cannot set group or direct_key.")


class ConversationMember(models.Model):
    """Per-user membership and read cursor within a conversation."""

    conversation = models.ForeignKey(Conversation, related_name="members", on_delete=models.CASCADE)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="conversation_memberships",
        on_delete=models.PROTECT,
    )
    joined_at = models.DateTimeField(auto_now_add=True)
    last_read_message_id = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["conversation", "user"], name="chat_conv_member_unique"),
        ]


class Message(models.Model):
    class Kind(models.TextChoices):
        TEXT = "text", "Text"
        PILOT = "pilot", "Pilot"
        EXPENSE_CARD = "expense_card", "Expense card"
        CONSENT_REQUEST = "consent_request", "Consent request"
        PAYMENT_REQUEST = "payment_request", "Payment request"
        REMINDER = "reminder", "Reminder"
        PROOF = "proof", "Proof"
        PROOF_RESULT = "proof_result", "Proof result"

    PILOT_KINDS = frozenset(
        {
            Kind.PILOT,
            Kind.EXPENSE_CARD,
            Kind.CONSENT_REQUEST,
            Kind.PAYMENT_REQUEST,
            Kind.REMINDER,
            Kind.PROOF_RESULT,
        }
    )

    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="sent_messages",
    )
    dedupe_key = models.CharField(max_length=128, blank=True, default="")
    group = models.ForeignKey(Group, null=True, blank=True, on_delete=models.CASCADE)
    kind = models.CharField(max_length=20, choices=Kind, default=Kind.TEXT)
    payload = models.JSONField(default=dict, blank=True)
    attachment = models.ImageField(upload_to=pilot_attachment_upload_to, null=True, blank=True)
    text = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["conversation", "id"], name="chat_message_conv_id_idx"),
            models.Index(fields=["group", "id"], name="chat_message_group_id_idx"),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(text__regex=r"[^[:space:]]"), name="chat_message_has_text"),
            models.CheckConstraint(
                condition=(
                    models.Q(sender__isnull=False)
                    | models.Q(
                        kind__in=[
                            "pilot",
                            "expense_card",
                            "consent_request",
                            "payment_request",
                            "reminder",
                            "proof_result",
                        ]
                    )
                ),
                name="chat_msg_sender_or_pilot_kind",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    kind__in=[
                        "text",
                        "pilot",
                        "expense_card",
                        "consent_request",
                        "payment_request",
                        "reminder",
                        "proof",
                        "proof_result",
                    ]
                ),
                name="chat_msg_valid_kind",
            ),
            models.UniqueConstraint(
                fields=["conversation", "dedupe_key"],
                condition=~models.Q(dedupe_key=""),
                name="chat_msg_unique_dedupe_key",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.sender_id is None and self.kind not in self.PILOT_KINDS:
            raise ValidationError("Non-Pilot messages require a sender.")
        if self.conversation_id:
            if self.conversation.kind == Conversation.Kind.GROUP and (
                self.sender_id is None or self.kind != self.Kind.TEXT
            ):
                raise ValidationError("Group conversations only allow human text messages.")
            if self.kind == self.Kind.PROOF and self.conversation.kind != Conversation.Kind.DIRECT:
                raise ValidationError("Proof messages are allowed only in direct conversations.")
