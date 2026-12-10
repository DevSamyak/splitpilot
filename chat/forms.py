from django import forms

from .models import Group
from .services import UPI_ID_RE


class JoinForm(forms.Form):
    display_name = forms.CharField(label="Chat name", max_length=30)


class GroupForm(JoinForm):
    name = forms.CharField(label="Group name", max_length=100)
    payment_mode = forms.ChoiceField(
        choices=Group.PaymentMode.choices, initial=Group.PaymentMode.DEMO,
        widget=forms.RadioSelect, help_text="Payment mode is fixed when you create the group.",
    )
    field_order = ["name", "display_name", "payment_mode"]


class UpiIdForm(forms.Form):
    upi_id = forms.CharField(
        label="Your UPI ID",
        max_length=100,
        required=False,
        help_text="Used as a fallback when you request a split without uploading a QR image.",
    )

    def clean_upi_id(self) -> str:
        cleaned = self.cleaned_data["upi_id"].strip()
        if cleaned and not UPI_ID_RE.fullmatch(cleaned):
            raise forms.ValidationError("Enter a valid UPI ID like name@bank, or leave it blank.")
        return cleaned
