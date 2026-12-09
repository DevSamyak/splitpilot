import secrets

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower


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
        ]


class Membership(models.Model):
    group = models.ForeignKey(Group, related_name="memberships", on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    display_name = models.CharField(max_length=30)
    upi_id = models.CharField(max_length=100, blank=True)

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
    group = models.ForeignKey(Group, on_delete=models.CASCADE)
    author = models.ForeignKey(Membership, null=True, on_delete=models.PROTECT)
    text = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["group", "id"], name="chat_message_group_id_idx")]
        constraints = [
            models.CheckConstraint(condition=models.Q(text__regex=r"[^[:space:]]"), name="chat_message_has_text"),
        ]
