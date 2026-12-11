from datetime import datetime
import uuid

from django.core.exceptions import ValidationError
from django.db import models


def expense_qr_upload_to(instance: "Expense", filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "png"
    if ext not in {"png", "jpg", "webp"}:
        ext = "png"
    return f"expenses/qr/group_{instance.group_id}/{uuid.uuid4().hex}.{ext}"


def draft_qr_upload_to(instance: "ExpenseDraft", filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "png"
    if ext not in {"png", "jpg", "webp"}:
        ext = "png"
    return f"expenses/drafts/group_{instance.group_id}/{uuid.uuid4().hex}.{ext}"


def proposal_qr_upload_to(instance: "ExpenseProposal", filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "png"
    if ext not in {"png", "jpg", "webp"}:
        ext = "png"
    return f"expenses/proposals/group_{instance.group_id}/{uuid.uuid4().hex}.{ext}"


def proof_image_upload_to(instance: "PaymentProof", filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "png"
    if ext not in {"png", "jpg", "webp"}:
        ext = "png"
    return f"expenses/proofs/share_{instance.share_id}/{uuid.uuid4().hex}.{ext}"


class Expense(models.Model):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        SETTLED = "settled", "Settled"
        CANCELLED = "cancelled", "Cancelled"

    group = models.ForeignKey("chat.Group", related_name="expenses", on_delete=models.CASCADE)
    payer = models.ForeignKey("chat.Membership", related_name="paid_expenses", on_delete=models.PROTECT)
    request_id = models.UUIDField(null=True, blank=True)
    title = models.CharField(max_length=100)
    total_paise = models.PositiveBigIntegerField()
    due_at = models.DateTimeField()
    heads_up_minutes = models.PositiveIntegerField(default=10)
    qr_image = models.ImageField(upload_to=expense_qr_upload_to, null=True, blank=True)
    qr_sha256 = models.CharField(max_length=64, blank=True)
    upi_uri = models.CharField(max_length=500, blank=True)
    status = models.CharField(max_length=12, choices=Status, default=Status.OPEN)
    payer_notified_at = models.DateTimeField(null=True, blank=True)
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
            models.UniqueConstraint(
                fields=["request_id"],
                condition=models.Q(request_id__isnull=False),
                name="unique_expense_request_id",
            ),
            models.CheckConstraint(condition=models.Q(total_paise__gt=0), name="expense_total_paise_gt_zero"),
            models.CheckConstraint(
                condition=models.Q(status__in=["open", "settled", "cancelled"]),
                name="expense_valid_status",
            ),
            models.CheckConstraint(
                condition=models.Q(title__regex=r"[^[:space:]]"),
                name="expense_has_title",
            ),
            models.CheckConstraint(
                condition=models.Q(heads_up_minutes__gte=0, heads_up_minutes__lte=1440),
                name="expense_valid_heads_up_minutes",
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
    heads_up_minutes = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status, default=Status.PENDING)
    initial_requested_at = models.DateTimeField(null=True, blank=True)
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
            models.CheckConstraint(
                condition=models.Q(heads_up_minutes__isnull=True)
                | models.Q(heads_up_minutes__gte=0, heads_up_minutes__lte=1440),
                name="share_valid_heads_up_minutes",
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

    def is_overdue(self, group_now: datetime) -> bool:
        return (
            self.expense.status == Expense.Status.OPEN
            and self.status == self.Status.PENDING
            and group_now >= self.expense.due_at
        )

    def __str__(self) -> str:
        return f"{self.member.display_name}: {self.amount_paise}p ({self.status})"


class ExpenseDraft(models.Model):
    request_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    group = models.ForeignKey("chat.Group", related_name="expense_drafts", on_delete=models.CASCADE)
    payer = models.ForeignKey("chat.Membership", related_name="expense_drafts", on_delete=models.CASCADE)
    title = models.CharField(max_length=100)
    total_paise = models.PositiveBigIntegerField()
    due_at = models.DateTimeField()
    split_mode = models.CharField(max_length=12)
    include_payer = models.BooleanField(default=True)
    payer_share_paise = models.PositiveBigIntegerField(default=0)
    participant_shares = models.JSONField(default=list)
    qr_image = models.ImageField(upload_to=draft_qr_upload_to)
    qr_sha256 = models.CharField(max_length=64)
    upi_uri = models.CharField(max_length=500, blank=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(condition=models.Q(total_paise__gt=0), name="draft_total_paise_gt_zero"),
            models.CheckConstraint(
                condition=models.Q(split_mode__in=["equal", "custom"]),
                name="draft_valid_split_mode",
            ),
            models.CheckConstraint(
                condition=models.Q(title__regex=r"[^[:space:]]"),
                name="draft_has_title",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.payer_id and self.group_id and self.payer.group_id != self.group_id:
            raise ValidationError({"payer": "Payer must belong to this group."})


class PaymentProof(models.Model):
    class Verdict(models.TextChoices):
        AWAITING_REVIEW = "awaiting_review", "Awaiting review"
        CONFIRMED = "confirmed", "Confirmed"
        REJECTED = "rejected", "Rejected"

    share = models.ForeignKey(ExpenseShare, related_name="proofs", on_delete=models.CASCADE)
    image = models.ImageField(upload_to=proof_image_upload_to)
    image_sha256 = models.CharField(max_length=64, db_index=True)
    extracted = models.JSONField(default=dict, blank=True)
    verdict = models.CharField(max_length=20, choices=Verdict, default=Verdict.AWAITING_REVIEW)
    reasons = models.JSONField(default=list, blank=True)
    utr = models.CharField(max_length=64, blank=True, default="")
    note = models.CharField(max_length=200, blank=True, default="")
    reviewed_by = models.ForeignKey(
        "chat.Membership",
        null=True,
        blank=True,
        related_name="reviewed_proofs",
        on_delete=models.PROTECT,
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["share", "-created_at", "-id"], name="proof_share_created_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(verdict__in=["awaiting_review", "confirmed", "rejected"]),
                name="proof_valid_verdict",
            ),
            models.UniqueConstraint(
                fields=["share"],
                condition=models.Q(verdict="awaiting_review"),
                name="unique_awaiting_proof_per_share",
            ),
            models.UniqueConstraint(
                fields=["utr"],
                condition=~models.Q(utr=""),
                name="unique_nonblank_proof_utr",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.reviewed_by_id and self.share_id:
            expense = self.share.expense
            if self.reviewed_by.group_id != expense.group_id or self.reviewed_by_id != expense.payer_id:
                raise ValidationError({"reviewed_by": "Only the expense payer can review a proof."})
        if self.verdict == self.Verdict.AWAITING_REVIEW:
            if self.reviewed_at is not None or self.reviewed_by_id is not None:
                raise ValidationError("Awaiting review proofs must not record a reviewer or review time.")
        elif self.verdict == self.Verdict.CONFIRMED and self.reviewed_at is None:
            raise ValidationError("Confirmed proofs require reviewed_at.")

    def __str__(self) -> str:
        return f"Proof #{self.pk} for share #{self.share_id} ({self.verdict})"


class ReminderLog(models.Model):
    class Kind(models.TextChoices):
        HEADS_UP = "heads_up", "Heads-up"
        OVERDUE = "overdue", "Overdue"
        ESCALATION = "escalation", "Escalation"

    share = models.ForeignKey(ExpenseShare, related_name="reminder_logs", on_delete=models.CASCADE)
    sent_on = models.DateField()
    kind = models.CharField(max_length=16, choices=Kind)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["share", "kind", "sent_on"], name="reminder_share_kind_date_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=["heads_up", "overdue", "escalation"]),
                name="reminder_valid_kind",
            ),
            models.UniqueConstraint(
                fields=["share"],
                condition=models.Q(kind="heads_up"),
                name="unique_heads_up_per_share",
            ),
            models.UniqueConstraint(
                fields=["share", "sent_on"],
                condition=models.Q(kind="overdue"),
                name="unique_overdue_per_share_date",
            ),
            models.UniqueConstraint(
                fields=["share"],
                condition=models.Q(kind="escalation"),
                name="unique_escalation_per_share",
            ),
        ]

    def __str__(self) -> str:
        return f"Reminder ({self.kind}) for share #{self.share_id} on {self.sent_on}"


class ExpenseProposal(models.Model):
    class Status(models.TextChoices):
        AWAITING_PAYER = "awaiting_payer", "Awaiting payer confirm"
        COLLECTING_CONSENT = "collecting_consent", "Asking splitters"
        CONFIRMED = "confirmed", "Confirmed"
        CANCELLED = "cancelled", "Cancelled"

    request_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    group = models.ForeignKey("chat.Group", related_name="expense_proposals", on_delete=models.CASCADE)
    payer = models.ForeignKey("chat.Membership", related_name="expense_proposals", on_delete=models.CASCADE)
    source_message = models.ForeignKey(
        "chat.Message",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="expense_proposals",
    )
    title = models.CharField(max_length=100)
    total_paise = models.PositiveBigIntegerField()
    due_at = models.DateTimeField()
    heads_up_minutes = models.PositiveIntegerField(default=10)
    split_mode = models.CharField(max_length=12, default="equal")
    include_payer = models.BooleanField(default=True)
    response_deadline_at = models.DateTimeField(null=True, blank=True)
    qr_image = models.ImageField(upload_to=proposal_qr_upload_to, null=True, blank=True)
    qr_sha256 = models.CharField(max_length=64, blank=True, default="")
    upi_uri = models.CharField(max_length=500, blank=True, default="")
    assumption_note = models.CharField(max_length=300, blank=True, default="")
    raw_prompt = models.CharField(max_length=500, blank=True, default="")
    status = models.CharField(max_length=24, choices=Status, default=Status.AWAITING_PAYER)
    created_expense = models.ForeignKey(
        Expense,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="origin_proposals",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["status", "response_deadline_at"], name="proposal_status_deadline_idx"),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(total_paise__gt=0), name="proposal_total_paise_gt_zero"),
            models.CheckConstraint(
                condition=models.Q(heads_up_minutes__gte=0, heads_up_minutes__lte=1440),
                name="proposal_valid_heads_up_minutes",
            ),
            models.CheckConstraint(
                condition=models.Q(split_mode__in=["equal", "custom"]),
                name="proposal_valid_split_mode",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["awaiting_payer", "collecting_consent", "confirmed", "cancelled"]),
                name="proposal_valid_status",
            ),
            models.CheckConstraint(
                condition=models.Q(title__regex=r"[^[:space:]]"),
                name="proposal_has_title",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.payer_id and self.group_id and self.payer.group_id != self.group_id:
            raise ValidationError({"payer": "Payer must belong to this group."})

    def __str__(self) -> str:
        return f"Proposal '{self.title}' ({self.status})"


class ExpenseProposalMember(models.Model):
    class Decision(models.TextChoices):
        PENDING = "pending", "Pending"
        YES = "yes", "Yes"
        NO = "no", "No"

    proposal = models.ForeignKey(ExpenseProposal, related_name="participants", on_delete=models.CASCADE)
    member = models.ForeignKey(
        "chat.Membership",
        related_name="expense_proposal_memberships",
        on_delete=models.CASCADE,
    )
    decision = models.CharField(max_length=12, choices=Decision, default=Decision.PENDING)
    custom_amount_paise = models.PositiveBigIntegerField(null=True, blank=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["proposal", "member"], name="unique_proposal_member"),
            models.CheckConstraint(
                condition=models.Q(decision__in=["pending", "yes", "no"]),
                name="proposal_member_valid_decision",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.proposal_id and self.member_id:
            if self.member.group_id != self.proposal.group_id:
                raise ValidationError({"member": "Participant must belong to the proposal's group."})
            if self.member_id == self.proposal.payer_id:
                raise ValidationError({"member": "Payer cannot owe a share on their own proposal."})

    def __str__(self) -> str:
        return f"{self.member.display_name}: {self.decision}"
