import secrets

from django.db import migrations, models

import accounts.models


def backfill_connect_tokens(apps, schema_editor):
    User = apps.get_model("accounts", "User")
    for user in User.objects.filter(connect_token__isnull=True).only("pk").iterator():
        while True:
            token = secrets.token_urlsafe(24)
            if not User.objects.filter(connect_token=token).exists():
                User.objects.filter(pk=user.pk).update(connect_token=token)
                break


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="connect_token",
            field=models.CharField(blank=True, max_length=48, null=True),
        ),
        migrations.RunPython(backfill_connect_tokens, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="user",
            name="connect_token",
            field=models.CharField(
                default=accounts.models.generate_connect_token,
                max_length=48,
                unique=True,
            ),
        ),
        migrations.RunSQL(
            sql="ALTER TABLE accounts_user ALTER COLUMN connect_token SET DEFAULT gen_random_uuid()::text;",
            reverse_sql="ALTER TABLE accounts_user ALTER COLUMN connect_token DROP DEFAULT;",
        ),
    ]
