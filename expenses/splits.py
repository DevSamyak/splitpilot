from collections.abc import Iterable, Mapping


class InvalidSplit(ValueError):
    """Raised when an expense split cannot be distributed cleanly in integer paise."""


def _require_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidSplit(f"{name} must be an integer number of paise.")
    return value


def equal_split(total_paise: int, n: int) -> list[int]:
    """Divide total_paise across n shares, assigning remainder paise to the first shares."""
    total_paise = _require_int(total_paise, "total_paise")
    if total_paise <= 0:
        raise InvalidSplit("Total amount must be greater than zero.")
    if isinstance(n, bool) or not isinstance(n, int) or n <= 0:
        raise InvalidSplit("Participant count must be a positive integer.")

    base, remainder = divmod(total_paise, n)
    return [base + 1] * remainder + [base] * (n - remainder)


def validate_custom_split(
    total_paise: int,
    payer_share_paise: int,
    shares: Mapping[int, int] | Iterable[int],
) -> None:
    """Verify custom debtor shares are positive integers summing to total minus payer_share."""
    total_paise = _require_int(total_paise, "total_paise")
    if total_paise <= 0:
        raise InvalidSplit("Total amount must be greater than zero.")

    payer_share_paise = _require_int(payer_share_paise, "payer_share_paise")
    if payer_share_paise < 0:
        raise InvalidSplit("Payer share cannot be negative.")

    raw_amounts = list(shares.values()) if isinstance(shares, Mapping) else list(shares)
    if not raw_amounts:
        raise InvalidSplit("Select at least one person to split with.")

    amounts = [_require_int(amount, "share amount") for amount in raw_amounts]
    if any(amount <= 0 for amount in amounts):
        raise InvalidSplit("Every participant's share must be greater than zero.")

    if payer_share_paise + sum(amounts) != total_paise:
        raise InvalidSplit("Custom shares plus your share must add up to the total amount.")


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


def format_rupees(paise: int | None) -> str:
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
