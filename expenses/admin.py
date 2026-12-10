from django.contrib import admin
from django.http import HttpRequest

from .models import Expense, ExpenseShare


class ExpenseShareInline(admin.TabularInline):
    model = ExpenseShare
    extra = 0
    readonly_fields = ("member", "amount_paise", "status", "paid_at", "paid_via", "razorpay_link_id")
    can_delete = False


@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    list_display = ("title", "group", "payer", "total_paise", "deadline", "status", "created_at")
    list_filter = ("status",)
    search_fields = ("title", "group__name", "payer__display_name")
    readonly_fields = ("qr_sha256", "created_at")
    inlines = (ExpenseShareInline,)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Expense | None = None) -> bool:
        return False
