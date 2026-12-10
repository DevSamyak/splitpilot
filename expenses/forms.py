from datetime import datetime, time
from decimal import Decimal, InvalidOperation
import re

from django import forms

from chat.models import Group, Membership
from .clock import ist_timezone, now as group_now, today as group_today
from .splits import InvalidSplit, validate_custom_split
from .uploads import InvalidUpload, validate_and_inspect_qr

MAX_AMOUNT_PAISE = 100_000_000  # ₹10,00,000 cap avoids integer/DB extremes.
RUPEE_AMOUNT_RE = re.compile(r"^\d+(?:\.\d{1,2})?$")


def parse_rupees_to_paise(raw_value: str, *, allow_zero: bool = False) -> int:
    cleaned = raw_value.strip()
    if not RUPEE_AMOUNT_RE.fullmatch(cleaned):
        raise forms.ValidationError("Enter an amount in rupees (for example, 500 or 125.50).")
    try:
        paise = int(Decimal(cleaned) * 100)
    except (InvalidOperation, ValueError) as exc:
        raise forms.ValidationError("Enter a valid rupee amount.") from exc
    if not allow_zero and paise <= 0:
        raise forms.ValidationError("Amount must be greater than ₹0.")
    if paise > MAX_AMOUNT_PAISE:
        raise forms.ValidationError("Enter an amount up to ₹10,00,000.")
    return paise


def format_paise_input(paise: int) -> str:
    whole, rem = divmod(int(paise), 100)
    return f"{whole}.{rem:02d}" if rem else str(whole)


class ExpenseRequestForm(forms.Form):
    SPLIT_CHOICES = [
        ("equal", "Split equally"),
        ("custom", "Custom amounts"),
    ]

    title = forms.CharField(
        label="What was this for?",
        max_length=100,
        widget=forms.TextInput(attrs={"placeholder": "Dinner, groceries, cab..."}),
    )
    total_rupees = forms.CharField(
        label="Total paid (₹)",
        widget=forms.TextInput(attrs={"inputmode": "decimal", "placeholder": "500"}),
    )
    due_date = forms.DateField(
        label="Pay by date",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    due_time = forms.TimeField(
        label="Pay by time (IST)",
        input_formats=["%H:%M", "%H:%M:%S"],
        widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
        error_messages={"required": "Enter a deadline time in IST."},
    )
    participants = forms.TypedMultipleChoiceField(
        label="Split with",
        coerce=int,
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    split_mode = forms.ChoiceField(
        label="How to split",
        choices=SPLIT_CHOICES,
        initial="equal",
        widget=forms.RadioSelect,
    )
    include_payer = forms.BooleanField(
        label="Include me in split",
        required=False,
        initial=True,
        help_text="Checked means your own share is subtracted from what others owe.",
    )
    payer_amount_rupees = forms.CharField(
        label="Your share (₹)",
        required=False,
        widget=forms.TextInput(attrs={"inputmode": "decimal", "placeholder": "0"}),
    )
    qr_file = forms.FileField(
        label="Your UPI QR image",
        required=True,
        help_text="Required for new requests. PNG, JPEG, or WebP up to 5 MB.",
        error_messages={"required": "Upload your UPI QR image (PNG, JPEG, or WebP)."},
    )

    def __init__(self, *args, group: Group, payer: Membership, allow_existing_qr: bool = False, **kwargs):
        self.group = group
        self.payer = payer
        self.allow_existing_qr = allow_existing_qr
        self.other_members = list(group.memberships.exclude(pk=payer.pk).order_by("pk"))

        initial = kwargs.setdefault("initial", {})
        current_now = group_now(group)
        group_date = current_now.date()
        initial.setdefault("due_date", group_date)
        initial.setdefault("due_time", time(23, 59))

        super().__init__(*args, **kwargs)
        self.fields["due_date"].widget.attrs["min"] = group_date.isoformat()
        self.fields["participants"].choices = [(m.pk, m.display_name) for m in self.other_members]
        if allow_existing_qr:
            self.fields["qr_file"].required = False
            self.fields["qr_file"].label = "Replace UPI QR image (optional)"
            self.fields["qr_file"].help_text = "Leave blank to keep your previewed QR, or upload a replacement."

        self.participant_rows: list[tuple[Membership, str]] = []
        for other in self.other_members:
            field_name = f"custom_amount_{other.pk}"
            self.fields[field_name] = forms.CharField(
                required=False,
                label=f"{other.display_name}'s share (₹)",
                widget=forms.TextInput(attrs={"inputmode": "decimal", "placeholder": "0"}),
            )
            self.participant_rows.append((other, field_name))

    def participant_inputs(self) -> list[dict]:
        selected_ids: set[int] = set()
        for raw_val in self["participants"].value() or []:
            try:
                selected_ids.add(int(raw_val))
            except (TypeError, ValueError):
                pass
        return [
            {
                "member": member,
                "field_name": field_name,
                "amount_field": self[field_name],
                "checked": member.pk in selected_ids,
            }
            for member, field_name in self.participant_rows
        ]

    def clean_title(self) -> str:
        cleaned = self.cleaned_data["title"].strip()
        if not cleaned or "\x00" in cleaned:
            raise forms.ValidationError("Enter a short title for this expense.")
        return cleaned

    def clean_total_rupees(self) -> str:
        raw = self.cleaned_data["total_rupees"]
        self._parsed_total_paise = parse_rupees_to_paise(raw, allow_zero=False)
        return raw

    def clean_due_date(self):
        due_date = self.cleaned_data["due_date"]
        if due_date < group_today(self.group):
            raise forms.ValidationError("Deadline date cannot be in the past.")
        return due_date

    def clean_participants(self) -> list[int]:
        participants = self.cleaned_data["participants"]
        if not participants:
            raise forms.ValidationError("Select at least one person to split this expense with.")
        return participants

    def clean_qr_file(self):
        uploaded = self.cleaned_data.get("qr_file")
        if not uploaded:
            if not self.allow_existing_qr:
                raise forms.ValidationError("Upload your UPI QR image (PNG, JPEG, or WebP).")
            return None
        try:
            validate_and_inspect_qr(uploaded)
        except InvalidUpload as exc:
            raise forms.ValidationError(str(exc)) from exc
        return uploaded

    def clean(self):
        cleaned = super().clean()
        due_date = cleaned.get("due_date")
        due_time = cleaned.get("due_time")
        if due_date is not None and due_time is not None:
            due_at = datetime.combine(due_date, due_time, tzinfo=ist_timezone())
            if due_at <= group_now(self.group):
                self.add_error("due_time", "Deadline must be later than the current IST time.")
            else:
                cleaned["due_at"] = due_at

        total_paise = getattr(self, "_parsed_total_paise", None)
        if total_paise is not None:
            cleaned["total_paise"] = total_paise

        participant_ids = cleaned.get("participants") or []
        split_mode = cleaned.get("split_mode")
        include_payer = bool(cleaned.get("include_payer"))
        if total_paise is None or not participant_ids or not split_mode:
            return cleaned

        if split_mode == "equal":
            share_count = len(participant_ids) + (1 if include_payer else 0)
            if total_paise < share_count:
                raise forms.ValidationError(
                    "Total amount is too small to split evenly into positive shares."
                )
            cleaned["custom_amounts"] = None
            cleaned["payer_share_paise"] = None
            return cleaned

        custom_amounts: dict[int, int] = {}
        has_custom_field_errors = False
        for pid in participant_ids:
            field_name = f"custom_amount_{pid}"
            raw_amt = (cleaned.get(field_name) or "").strip()
            if not raw_amt:
                self.add_error(field_name, "Enter an amount for this person.")
                has_custom_field_errors = True
                continue
            try:
                custom_amounts[pid] = parse_rupees_to_paise(raw_amt, allow_zero=False)
            except forms.ValidationError as exc:
                self.add_error(field_name, exc.message)
                has_custom_field_errors = True

        payer_share_paise = 0
        if include_payer:
            raw_payer = (cleaned.get("payer_amount_rupees") or "").strip()
            if not raw_payer:
                self.add_error(
                    "payer_amount_rupees",
                    "Enter your share in rupees, or uncheck 'Include me in split'.",
                )
                has_custom_field_errors = True
            else:
                try:
                    payer_share_paise = parse_rupees_to_paise(raw_payer, allow_zero=True)
                except forms.ValidationError as exc:
                    self.add_error("payer_amount_rupees", exc.message)
                    has_custom_field_errors = True

        if has_custom_field_errors:
            return cleaned

        try:
            validate_custom_split(total_paise, payer_share_paise, custom_amounts)
        except InvalidSplit as exc:
            raise forms.ValidationError(str(exc)) from exc

        cleaned["custom_amounts"] = custom_amounts
        cleaned["payer_share_paise"] = payer_share_paise
        return cleaned
