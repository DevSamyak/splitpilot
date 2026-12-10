from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("chat", "0006_conversation_constraints_and_triggers"),
    ]

    operations = [
        migrations.RemoveIndex(
            model_name="message",
            name="chat_msg_recip_id_idx",
        ),
        migrations.RemoveField(
            model_name="message",
            name="recipient",
        ),
        migrations.RemoveField(
            model_name="message",
            name="author",
        ),
        migrations.RemoveField(
            model_name="membership",
            name="pilot_last_seen_id",
        ),
    ]
