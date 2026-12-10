from datetime import datetime, time
from zoneinfo import ZoneInfo

from django.db import migrations
from django.utils import timezone


IST = ZoneInfo("Asia/Kolkata")


def backfill_due_at(apps, schema_editor):
    Expense = apps.get_model("expenses", "Expense")
    for expense in Expense.objects.filter(due_at__isnull=True).iterator():
        if expense.deadline is not None:
            expense.due_at = datetime.combine(expense.deadline, time(23, 59), tzinfo=IST)
            expense.save(update_fields=["due_at"])


def reverse_backfill_deadline(apps, schema_editor):
    Expense = apps.get_model("expenses", "Expense")
    for expense in Expense.objects.filter(due_at__isnull=False).iterator():
        expense.deadline = timezone.localtime(expense.due_at, IST).date()
        expense.save(update_fields=["deadline"])


class Migration(migrations.Migration):

    dependencies = [
        ("expenses", "0002_expense_due_at_nullable"),
    ]

    operations = [
        migrations.RunPython(backfill_due_at, reverse_code=reverse_backfill_deadline),
    ]
