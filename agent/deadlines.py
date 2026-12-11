from __future__ import annotations

from datetime import datetime, time, timedelta
import re

from django.utils import timezone

from expenses.clock import ist_timezone


_MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_WEEKDAY_MAP = {
    "monday": 0, "mon": 0, "somvar": 0,
    "tuesday": 1, "tue": 1, "tues": 1, "mangalvar": 1,
    "wednesday": 2, "wed": 2, "budhvar": 2,
    "thursday": 3, "thu": 3, "thurs": 3, "guruvar": 3,
    "friday": 4, "fri": 4, "shukravar": 4,
    "saturday": 5, "sat": 5, "shanivar": 5,
    "sunday": 6, "sun": 6, "ravivar": 6,
}


def _extract_time_of_day(text: str) -> tuple[time | None, bool]:
    """Return parsed time (default 18:00 / 21:00 hint) and whether an explicit clock time appeared."""
    lower = text.lower()
    # Match e.g. "18:00", "6:30 pm", "6pm", "8 baje", "10:15am"
    clock_match = re.search(
        r"\b(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm|baje)?\b",
        lower,
    )
    if clock_match:
        hour = int(clock_match.group("hour"))
        minute = int(clock_match.group("minute") or 0)
        ampm = clock_match.group("ampm") or ""
        # Avoid interpreting day numbers like "15 dec" as 15:00 unless ":" or am/pm/baje is present
        has_time_marker = (":" in clock_match.group(0)) or bool(ampm)
        if has_time_marker and 0 <= minute <= 59:
            if ampm == "pm" and 1 <= hour <= 11:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
            elif ampm == "baje":
                if ("sham" in lower or "raat" in lower or "evening" in lower or "tonight" in lower) and 1 <= hour <= 11:
                    hour += 12
            if 0 <= hour <= 23:
                return time(hour, minute), True

    if any(word in lower for word in ("tonight", "aaj raat", "raat")):
        return time(21, 0), False
    if any(word in lower for word in ("evening", "sham", "shaam")):
        return time(19, 0), False
    if any(word in lower for word in ("morning", "subah")):
        return time(10, 0), False
    if any(word in lower for word in ("noon", "afternoon", "dopahar")):
        return time(13, 0), False
    return None, False


def parse_deadline_text(deadline_text: str, *, reference_now: datetime) -> datetime | None:
    """Parse natural English/Hinglish deadline phrases into an aware Asia/Kolkata datetime."""
    cleaned = (deadline_text or "").strip()
    if not cleaned:
        return None

    tz = ist_timezone()
    now_ist = timezone.localtime(reference_now, tz)
    lower = cleaned.lower()

    # Relative offset: "in 30 minutes", "in 2 hours", "2 ghante mein"
    rel_match = re.search(
        r"\b(?:in\s+)?(\d{1,3})\s*(min|mins|minute|minutes|hr|hrs|hour|hours|ghante|ghanta|day|days|din)\b",
        lower,
    )
    if rel_match and any(kw in lower for kw in ("in ", "mein", "me ", "bad", "baad", "from now")):
        qty = int(rel_match.group(1))
        unit = rel_match.group(2)
        if qty > 0:
            if unit.startswith(("min",)):
                return (now_ist + timedelta(minutes=qty)).replace(second=0, microsecond=0)
            if unit.startswith(("hr", "hour", "ghant")):
                return (now_ist + timedelta(hours=qty)).replace(second=0, microsecond=0)
            if unit.startswith(("day", "din")):
                return (now_ist + timedelta(days=qty)).replace(second=0, microsecond=0)

    # Remove relative/date numbers from time extraction when matching explicit dates like "15 dec"
    date_match_dmy = re.search(r"\b(\d{1,2})\s+([a-z]+)(?:\s+(\d{4}))?\b", lower)
    date_match_mdy = re.search(r"\b([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b", lower)
    target_date = None

    if date_match_dmy and date_match_dmy.group(2) in _MONTH_MAP:
        day = int(date_match_dmy.group(1))
        month = _MONTH_MAP[date_match_dmy.group(2)]
        year = int(date_match_dmy.group(3)) if date_match_dmy.group(3) else now_ist.year
        try:
            candidate = datetime(year, month, day).date()
            if not date_match_dmy.group(3) and candidate < now_ist.date():
                candidate = datetime(year + 1, month, day).date()
            target_date = candidate
        except ValueError:
            return None
        time_input = (lower[: date_match_dmy.start()] + " " + lower[date_match_dmy.end() :]).strip()
    elif date_match_mdy and date_match_mdy.group(1) in _MONTH_MAP:
        month = _MONTH_MAP[date_match_mdy.group(1)]
        day = int(date_match_mdy.group(2))
        year = int(date_match_mdy.group(3)) if date_match_mdy.group(3) else now_ist.year
        try:
            candidate = datetime(year, month, day).date()
            if not date_match_mdy.group(3) and candidate < now_ist.date():
                candidate = datetime(year + 1, month, day).date()
            target_date = candidate
        except ValueError:
            return None
        time_input = (lower[: date_match_mdy.start()] + " " + lower[date_match_mdy.end() :]).strip()
    else:
        time_input = lower
        if any(w in lower for w in ("tomorrow", "kal")):
            target_date = now_ist.date() + timedelta(days=1)
        elif any(w in lower for w in ("today", "tonight", "aaj")):
            target_date = now_ist.date()
        else:
            for name, weekday_idx in _WEEKDAY_MAP.items():
                if re.search(rf"\b{re.escape(name)}\b", lower):
                    days_ahead = (weekday_idx - now_ist.weekday()) % 7
                    if days_ahead == 0:
                        days_ahead = 7
                    target_date = now_ist.date() + timedelta(days=days_ahead)
                    break

    parsed_time, _explicit = _extract_time_of_day(time_input)
    if target_date is None and parsed_time is None:
        return None
    if target_date is None:
        target_date = now_ist.date()
        candidate_dt = timezone.make_aware(datetime.combine(target_date, parsed_time), tz)
        if candidate_dt <= now_ist:
            candidate_dt += timedelta(days=1)
        return candidate_dt

    chosen_time = parsed_time or time(18, 0)
    candidate_dt = timezone.make_aware(datetime.combine(target_date, chosen_time), tz)
    if candidate_dt <= now_ist:
        return None
    return candidate_dt


def parse_rupees_to_paise(amount_text: str) -> int | None:
    """Strictly parse rupee text like '500', '₹1,250.50', or '166.67' into positive integer paise."""
    cleaned = (amount_text or "").strip().replace(",", "")
    cleaned = re.sub(r"^(?:rs\.?|inr|₹)\s*", "", cleaned, flags=re.IGNORECASE).strip()
    match = re.fullmatch(r"(\d{1,7})(?:\.(\d{1,2}))?", cleaned)
    if not match:
        return None
    rupees = int(match.group(1))
    paise_part = match.group(2) or ""
    if len(paise_part) == 1:
        paise_part = f"{paise_part}0"
    paise = int(paise_part or "0")
    total = rupees * 100 + paise
    return total if total > 0 else None
