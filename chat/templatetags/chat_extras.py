from django import template
from django.utils import timezone

from expenses.clock import ist_timezone

register = template.Library()


@register.filter
def dict_get(mapping, key):
    if isinstance(mapping, dict):
        return mapping.get(key)
    return None


@register.filter
def abs_int(value) -> int:
    try:
        return abs(int(value))
    except (TypeError, ValueError):
        return 0


@register.filter
def avatar_palette(identifier) -> str:
    """Deterministic 8-colour non-violet avatar class from a user or group ID."""
    try:
        idx = abs(int(identifier)) % 8
    except (TypeError, ValueError):
        idx = 0
    return f"sp-av-{idx}"


@register.filter
def short_rel_time(dt) -> str:
    """Compact sidebar timestamp ('14:05', 'Yesterday', '12 Dec')."""
    if not dt:
        return ""
    ist = ist_timezone()
    local_dt = timezone.localtime(dt, ist)
    today_date = timezone.localtime(timezone.now(), ist).date()
    diff_days = (today_date - local_dt.date()).days
    if diff_days == 0:
        return local_dt.strftime("%H:%M")
    if diff_days == 1:
        return "Yesterday"
    return f"{local_dt.day} {local_dt.strftime('%b')}"
