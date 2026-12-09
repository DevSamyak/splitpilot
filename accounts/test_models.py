import pytest#
from django.contrib.auth import authenticate, get_user_model


@pytest.mark.django_db
def test_account_can_authenticate_with_username():
    user_model = get_user_model()
    assert user_model._meta.label == "accounts.User"
    account = user_model.objects.create_user(
        username="demo-member", first_name="Aman", password="example-only"
    )
    assert authenticate(username="demo-member", password="example-only") == account
