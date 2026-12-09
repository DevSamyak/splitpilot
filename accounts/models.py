from django.contrib.auth.models import AbstractUser


class User(AbstractUser):
    """SplitPilot account, with first_name used as the chat name."""
