from django.contrib import admin
from django.http import HttpRequest

from .models import Expense, ExpenseShare, PaymentProof, ReminderLog


class ExpenseShareInline(admin.TabularInline):
    model = ExpenseShare
    extra = 0
    readonly_fields = ("member", "amount_paise", "status", "paid_at", "paid_via", "razorpay_link_id")
    can_delete = False


@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    list_display = ("title", "group", "payer", "total_paise", "due_at", "status", "created_at")
    list_filter = ("status",)
    search_fields = ("title", "group__name", "payer__display_name")
    readonly_fields = ("qr_sha256", "created_at")
    inlines = (ExpenseShareInline,)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Expense | None = None) -> bool:
        return False


@admin.register(PaymentProof)
class PaymentProofAdmin(admin.ModelAdmin):
    list_display = ("id", "share", "verdict", "reviewed_by", "reviewed_at", "created_at")
    list_filter = ("verdict",)
    readonly_fields = ("image_sha256", "extracted", "reasons", "reviewed_by", "reviewed_at", "created_at")

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: PaymentProof | None = None) -> bool:
        return False


@admin.register(ReminderLog)
class ReminderLogAdmin(admin.ModelAdmin):
    list_display = ("id", "share", "kind", "sent_on", "created_at")
    list_filter = ("kind", "sent_on")
    readonly_fields = ("share", "kind", "sent_on", "created_at")

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: ReminderLog | None = None) -> bool:
        return False
