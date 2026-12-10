from datetime import date
import uuid

from django.core.exceptions import ValidationError
from django.db import models


def expense_qr_upload_to(instance: "Expense", filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "png"
    if ext not in {"png", "jpg", "webp"}:
        ext = "png"
    return f"expenses/qr/group_{instance.group_id}/{uuid.uuid4().hex}.{ext}"


class Expense(models.Model):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        SETTLED = "settled", "Settled"
        CANCELLED = "cancelled", "Cancelled"

    group = models.ForeignKey("chat.Group", related_name="expenses", on_delete=models.CASCADE)
    payer = models.ForeignKey("chat.Membership", related_name="paid_expenses", on_delete=models.PROTECT)
    title = models.CharField(max_length=100)
    total_paise = models.PositiveBigIntegerField()
    deadline = models.DateField()
    qr_image = models.ImageField(upload_to=expense_qr_upload_to, null=True, blank=True)
    qr_sha256 = models.CharField(max_length=64, blank=True)
    upi_uri = models.CharField(max_length=500, blank=True)
    status = models.CharField(max_length=12, choices=Status, default=Status.OPEN)
    source_message = models.ForeignKey(
        "chat.Message",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sourced_expenses",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["group", "-created_at", "-id"], name="expense_group_created_idx"),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(total_paise__gt=0), name="expense_total_paise_gt_zero"),
            models.CheckConstraint(
                condition=models.Q(status__in=["open", "settled", "cancelled"]),
                name="expense_valid_status",
            ),
            models.CheckConstraint(
                condition=models.Q(title__regex=r"[^[:space:]]"),
                name="expense_has_title",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.payer_id and self.group_id and self.payer.group_id != self.group_id:
            raise ValidationError({"payer": "Payer must belong to this group."})

    def __str__(self) -> str:
        return f"{self.title} ({self.group.name})"


class ExpenseShare(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        AWAITING_REVIEW = "awaiting_review", "Awaiting review"
        PAID = "paid", "Paid"
        WAIVED = "waived", "Waived"

    class PaidVia(models.TextChoices):
        RAZORPAY = "razorpay", "Razorpay"
        SCREENSHOT = "screenshot", "Screenshot"
        MANUAL = "manual", "Manual"

    expense = models.ForeignKey(Expense, related_name="shares", on_delete=models.CASCADE)
    member = models.ForeignKey("chat.Membership", related_name="expense_shares", on_delete=models.PROTECT)
    amount_paise = models.PositiveBigIntegerField()
    status = models.CharField(max_length=20, choices=Status, default=Status.PENDING)
    paid_at = models.DateTimeField(null=True, blank=True)
    paid_via = models.CharField(max_length=16, choices=PaidVia, blank=True)
    razorpay_link_id = models.CharField(max_length=64, blank=True)
    razorpay_link_url = models.URLField(max_length=300, blank=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["expense", "member"], name="unique_share_per_expense_member"),
            models.UniqueConstraint(
                fields=["razorpay_link_id"],
                condition=~models.Q(razorpay_link_id=""),
                name="unique_nonblank_razorpay_link_id",
            ),
            models.CheckConstraint(condition=models.Q(amount_paise__gt=0), name="share_amount_paise_gt_zero"),
            models.CheckConstraint(
                condition=models.Q(status__in=["pending", "awaiting_review", "paid", "waived"]),
                name="share_valid_status",
            ),
            models.CheckConstraint(
                condition=models.Q(paid_via__in=["", "razorpay", "screenshot", "manual"]),
                name="share_valid_paid_via",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.expense_id and self.member_id:
            if self.member.group_id != self.expense.group_id:
                raise ValidationError({"member": "Debtor must belong to the expense's group."})
            if self.member_id == self.expense.payer_id:
                raise ValidationError({"member": "Payer cannot owe a share on their own expense."})
        if self.status == self.Status.PAID:
            if self.paid_at is None or not self.paid_via:
                raise ValidationError("Paid shares require paid_at and paid_via.")
        elif self.paid_at is not None or self.paid_via:
            raise ValidationError("Unpaid shares must not set paid_at or paid_via.")

    def is_overdue(self, group_today: date) -> bool:
        return (
            self.expense.status == Expense.Status.OPEN
            and self.status == self.Status.PENDING
            and group_today > self.expense.deadline
        )

    def __str__(self) -> str:
        return f"{self.member.display_name}: {self.amount_paise}p ({self.status})"
