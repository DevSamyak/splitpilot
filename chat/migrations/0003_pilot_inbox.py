import django.db.models.deletion
from django.db import migrations, models

import chat.models


class Migration(migrations.Migration):

    dependencies = [
        ("chat", "0002_message"),
    ]

    operations = [
        migrations.AlterField(
            model_name="message",
            name="author",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="chat.membership",
            ),
        ),
        migrations.AddField(
            model_name="membership",
            name="pilot_last_seen_id",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="message",
            name="attachment",
            field=models.ImageField(blank=True, null=True, upload_to=chat.models.pilot_attachment_upload_to),
        ),
        migrations.AddField(
            model_name="message",
            name="kind",
            field=models.CharField(
                choices=[
                    ("text", "Text"),
                    ("pilot", "Pilot"),
                    ("expense_card", "Expense card"),
                    ("payment_request", "Payment request"),
                    ("reminder", "Reminder"),
                    ("proof_result", "Proof result"),
                ],
                default="text",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="message",
            name="payload",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="message",
            name="recipient",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="pilot_messages",
                to="chat.membership",
            ),
        ),
        migrations.AddIndex(
            model_name="message",
            index=models.Index(fields=["group", "recipient", "id"], name="chat_msg_recip_id_idx"),
        ),
        migrations.AddConstraint(
            model_name="group",
            constraint=models.CheckConstraint(
                condition=models.Q(("payment_mode", "demo")) | models.Q(("simulated_today__isnull", True)),
                name="valid_group_simulated_today",
            ),
        ),
        migrations.AddConstraint(
            model_name="message",
            constraint=models.CheckConstraint(
                condition=models.Q(("author__isnull", False)) | models.Q(("recipient__isnull", False)),
                name="chat_msg_author_or_recipient",
            ),
        ),
        migrations.AddConstraint(
            model_name="message",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("kind__in", ["text", "pilot", "expense_card", "payment_request", "reminder", "proof_result"])
                ),
                name="chat_msg_valid_kind",
            ),
        ),
    ]
