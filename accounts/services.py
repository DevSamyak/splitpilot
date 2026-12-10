from django.db import IntegrityError, transaction

from .forms import SignupForm
from .models import User, generate_connect_token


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


@transaction.atomic
def regenerate_connect_token(*, user: User) -> str:
    """Rotate the user's personal /c/<token>/ link so the previous token immediately stops working."""
    locked_user = User.objects.select_for_update().get(pk=user.pk)
    previous = locked_user.connect_token
    new_token = generate_connect_token()
    while new_token == previous:
        new_token = generate_connect_token()
    locked_user.connect_token = new_token
    locked_user.full_clean(exclude=["password"])
    locked_user.save(update_fields=["connect_token"])
    user.connect_token = new_token
    return new_token
