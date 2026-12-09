import pytest
from django.test import Client
from django.utils.http import urlencode

from accounts.models import User

pytestmark = pytest.mark.django_db


@pytest.fixture
def signup_data():
    return {
        "username": "ira",
        "first_name": " Ira ",
        "password1": "fictitious-cabin-82",
        "password2": "fictitious-cabin-82",
    }


def test_signup_starts_session_and_logout_requires_post(client, signup_data):
    assert client.post("/signup/", signup_data, secure=True).url == "/groups/"
    user = User.objects.get(username="ira")
    assert user.first_name == "Ira"
    assert user.check_password(signup_data["password1"])
    assert client.get("/", secure=True).url == "/groups/"
    assert "Ira" in client.get("/groups/", secure=True).text
    assert client.get("/logout/", secure=True).status_code == 405
    assert client.post("/logout/", secure=True).url == "/"
    assert client.get("/groups/", secure=True).url == "/login/?next=/groups/"


@pytest.mark.parametrize("changes,field", [
    ({"first_name": "  "}, "first_name"),
    ({"first_name": "a" * 31}, "first_name"),
    ({"password1": "123", "password2": "123"}, "password2"),
    ({"password2": "different"}, "password2"),
])
def test_invalid_signup(client, signup_data, changes, field):
    response = client.post("/signup/", signup_data | changes, secure=True)
    assert field in response.context["form"].errors
    assert not User.objects.exists()
    assert "_auth_user_id" not in client.session


def test_duplicate_username(client, signup_data):
    User.objects.create_user(username="ira")
    response = client.post("/signup/", signup_data, secure=True)
    assert "username" in response.context["form"].errors
    assert "_auth_user_id" not in client.session


def test_invite_survives_switching_forms_and_validation(client, signup_data):
    invite = "/join/sample/?from=chat&tab=members"
    query = urlencode({"next": invite})
    for page, other in [("login", "signup"), ("signup", "login")]:
        response = client.get(f"/{page}/?{query}", secure=True)
        assert f'href="/{other}/?{query}"' in response.text
    response = client.post("/signup/", {"next": invite}, secure=True)
    assert response.context["next"] == invite
    assert client.post("/signup/", signup_data | {"next": invite}, secure=True).url == invite


@pytest.mark.parametrize("page", ["signup", "login"])
@pytest.mark.parametrize("destination,expected", [
    ("https://outside.example/", "/groups/"),
    ("//outside.example/", "/groups/"),
    ("/join/sample/", "/join/sample/"),
])
def test_redirect_destination(client, signup_data, page, destination, expected):
    data = signup_data
    if page == "login":
        User.objects.create_user(username="ira", password=data["password1"])
        data = {"username": "ira", "password": data["password1"]}
    response = client.post(f"/{page}/", data | {"next": destination}, secure=True)
    assert response.url == expected
    assert "_auth_user_id" in client.session


def test_logout_requires_csrf(signup_data):
    client = Client(enforce_csrf_checks=True)
    client.force_login(User.objects.create_user(username=signup_data["username"]))
    assert client.post("/logout/", secure=True).status_code == 403
    assert "_auth_user_id" in client.session
