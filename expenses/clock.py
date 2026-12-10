from datetime import date
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from chat.models import Group


def today(group: Group | None = None) -> date:
    """Return the active date for a group, honouring simulated_today when set."""
    if group is not None and group.simulated_today is not None:
        return group.simulated_today
    return timezone.localtime(timezone.now(), ZoneInfo(settings.TIME_ZONE)).date()
