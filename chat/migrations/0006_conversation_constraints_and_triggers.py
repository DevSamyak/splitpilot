import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("chat", "0005_backfill_conversations"),
    ]

    operations = [
        migrations.AlterField(
            model_name="message",
            name="conversation",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="messages",
                to="chat.conversation",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="message",
            name="chat_msg_author_or_recipient",
        ),
        migrations.AddConstraint(
            model_name="message",
            constraint=models.CheckConstraint(
                condition=models.Q(("sender__isnull", False))
                | models.Q(
                    (
                        "kind__in",
                        ["pilot", "expense_card", "payment_request", "reminder", "proof_result"],
                    )
                ),
                name="chat_msg_sender_or_pilot_kind",
            ),
        ),
        migrations.AddConstraint(
            model_name="message",
            constraint=models.UniqueConstraint(
                condition=models.Q(("dedupe_key", ""), _negated=True),
                fields=("conversation", "dedupe_key"),
                name="chat_msg_unique_dedupe_key",
            ),
        ),
        migrations.RunSQL(
            sql="""
                CREATE FUNCTION chat_enforce_group_message_rules() RETURNS trigger
                LANGUAGE plpgsql AS $$
                DECLARE
                    conv_kind text;
                BEGIN
                    SELECT kind INTO conv_kind FROM chat_conversation WHERE id = NEW.conversation_id;
                    IF conv_kind = 'group' AND (NEW.sender_id IS NULL OR NEW.kind <> 'text') THEN
                        RAISE EXCEPTION 'Pilot or non-text messages are not allowed in a group conversation'
                            USING ERRCODE = '23514';
                    END IF;
                    RETURN NEW;
                END;
                $$;
                CREATE TRIGGER chat_group_message_rules
                BEFORE INSERT OR UPDATE ON chat_message FOR EACH ROW
                EXECUTE FUNCTION chat_enforce_group_message_rules();

                CREATE FUNCTION chat_keep_conversation_kind() RETURNS trigger
                LANGUAGE plpgsql AS $$
                BEGIN
                    IF OLD.kind IS DISTINCT FROM NEW.kind THEN
                        RAISE EXCEPTION 'Conversation kind cannot be changed'
                            USING ERRCODE = '23514';
                    END IF;
                    RETURN NEW;
                END;
                $$;
                CREATE TRIGGER chat_fixed_conversation_kind
                BEFORE UPDATE ON chat_conversation FOR EACH ROW
                WHEN (OLD.kind IS DISTINCT FROM NEW.kind)
                EXECUTE FUNCTION chat_keep_conversation_kind();
            """,
            reverse_sql="""
                DROP TRIGGER chat_fixed_conversation_kind ON chat_conversation;
                DROP FUNCTION chat_keep_conversation_kind();
                DROP TRIGGER chat_group_message_rules ON chat_message;
                DROP FUNCTION chat_enforce_group_message_rules();
            """,
        ),
    ]
