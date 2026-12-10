from django import template

register = template.Library()


def _format_indian_digits(whole: int) -> str:
    digits = str(whole)
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while len(head) > 2:
        groups.append(head[-2:])
        head = head[:-2]
    if head:
        groups.append(head)
    return ",".join(reversed(groups)) + "," + tail


@register.filter
def rupees(paise: int | None) -> str:
    """Format integer paise as an Indian rupee string (e.g. 50000 -> ₹500, 16667 -> ₹166.67)."""
    if paise is None or paise == "":
        return ""
    value = int(paise)
    sign = "-" if value < 0 else ""
    whole, rem = divmod(abs(value), 100)
    formatted_whole = _format_indian_digits(whole)
    if rem:
        return f"{sign}₹{formatted_whole}.{rem:02d}"
    return f"{sign}₹{formatted_whole}"
