from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("expenses", "0003_backfill_expense_due_at"),
    ]

    operations = [
        migrations.AlterField(
            model_name="expense",
            name="due_at",
            field=models.DateTimeField(),
        ),
        migrations.RemoveField(
            model_name="expense",
            name="deadline",
        ),
    ]
