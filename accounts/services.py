from django.db import IntegrityError, transaction

from .forms import SignupForm
from .models import User


def register_user(form: SignupForm) -> User | None:
    try:
        with transaction.atomic():
            return form.save()
    except IntegrityError:
        # Another signup can claim this username after form validation.
        if User.objects.filter(username=form.cleaned_data["username"]).exists():
            form.add_error("username", "This username is already taken.")
            return None
        raise
