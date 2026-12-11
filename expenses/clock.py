from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from chat.models import Group


def ist_timezone() -> ZoneInfo:
    return ZoneInfo(settings.TIME_ZONE)


def local_date(instant: datetime) -> date:
    """Return the calendar date in the project's local timezone (Asia/Kolkata)."""
    return timezone.localtime(instant, ist_timezone()).date()


def is_simulated(group: Group | None = None) -> bool:
    """Return True when the given demo group is running on simulated time."""
    return (
        group is not None
        and group.payment_mode == Group.PaymentMode.DEMO
        and (group.simulated_now is not None or group.simulated_today is not None)
    )


def now(group: Group | None = None) -> datetime:
    """Return the aware IST instant for a group, honouring simulated_now then simulated_today."""
    tz = ist_timezone()
    real_local = timezone.localtime(timezone.now(), tz)
    if group is not None and group.payment_mode == Group.PaymentMode.DEMO:
        if group.simulated_now is not None:
            return timezone.localtime(group.simulated_now, tz)
        if group.simulated_today is not None:
            return datetime.combine(group.simulated_today, real_local.time(), tzinfo=tz)
    return real_local


def today(group: Group | None = None) -> date:
    """Return the active local calendar date for a group."""
    return now(group).date()
