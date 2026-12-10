import secrets

from django.contrib.auth.models import AbstractUser
from django.db import models


def generate_connect_token() -> str:
    return secrets.token_urlsafe(24)


class User(AbstractUser):
    """SplitPilot account, with first_name used as the chat name."""

    connect_token = models.CharField(
        max_length=48,
        unique=True,
        default=generate_connect_token,
    )

    def save(self, *args, **kwargs):
        if not self.connect_token:
            self.connect_token = generate_connect_token()
        return super().save(*args, **kwargs)
