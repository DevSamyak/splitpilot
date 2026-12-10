import uuid

import django.db.models.deletion
from django.db import migrations, models

import expenses.models


class Migration(migrations.Migration):

    dependencies = [
        ("chat", "0003_pilot_inbox"),
        ("expenses", "0004_require_due_at_remove_deadline"),
    ]

    operations = [
        migrations.AddField(
            model_name="expense",
            name="payer_notified_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="expense",
            name="request_id",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="expenseshare",
            name="initial_requested_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name="ExpenseDraft",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("request_id", models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
                ("title", models.CharField(max_length=100)),
                ("total_paise", models.PositiveBigIntegerField()),
                ("due_at", models.DateTimeField()),
                ("split_mode", models.CharField(max_length=12)),
                ("include_payer", models.BooleanField(default=True)),
                ("payer_share_paise", models.PositiveBigIntegerField(default=0)),
                ("participant_shares", models.JSONField(default=list)),
                ("qr_image", models.ImageField(upload_to=expenses.models.draft_qr_upload_to)),
                ("qr_sha256", models.CharField(max_length=64)),
                ("upi_uri", models.CharField(blank=True, max_length=500)),
                ("consumed_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "group",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="expense_drafts",
                        to="chat.group",
                    ),
                ),
                (
                    "payer",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="expense_drafts",
                        to="chat.membership",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at", "-pk"],
            },
        ),
        migrations.AddConstraint(
            model_name="expense",
            constraint=models.UniqueConstraint(
                condition=models.Q(("request_id__isnull", False)),
                fields=("request_id",),
                name="unique_expense_request_id",
            ),
        ),
        migrations.AddConstraint(
            model_name="expensedraft",
            constraint=models.CheckConstraint(condition=models.Q(("total_paise__gt", 0)), name="draft_total_paise_gt_zero"),
        ),
        migrations.AddConstraint(
            model_name="expensedraft",
            constraint=models.CheckConstraint(
                condition=models.Q(("split_mode__in", ["equal", "custom"])),
                name="draft_valid_split_mode",
            ),
        ),
        migrations.AddConstraint(
            model_name="expensedraft",
            constraint=models.CheckConstraint(condition=models.Q(("title__regex", "[^[:space:]]")), name="draft_has_title"),
        ),
    ]
