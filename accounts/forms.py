from django import forms
from django.contrib.auth.forms import UserCreationForm

from .models import User


class SignupForm(UserCreationForm):
    first_name = forms.CharField(label="Chat name", max_length=30)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("first_name", "username")
