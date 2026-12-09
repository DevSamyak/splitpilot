from django import forms

from .models import Group


class JoinForm(forms.Form):
    display_name = forms.CharField(label="Chat name", max_length=30)


class GroupForm(JoinForm):
    name = forms.CharField(label="Group name", max_length=100)
    payment_mode = forms.ChoiceField(
        choices=Group.PaymentMode.choices, initial=Group.PaymentMode.DEMO,
        widget=forms.RadioSelect, help_text="Payment mode is fixed when you create the group.",
    )
    field_order = ["name", "display_name", "payment_mode"]
