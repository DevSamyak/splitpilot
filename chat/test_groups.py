from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connections, transaction
from django.urls import reverse

from accounts.models import User
from .models import ActivityLog, Group, Membership
from .services import MAX_GROUP_MEMBERS, GroupFull, create_group, join_group

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner():
    return User.objects.create_user(username="owner", first_name="Aman")


@pytest.fixture
def guest():
    return User.objects.create_user(username="guest", first_name="Mira")


@pytest.fixture
def group(owner):
    return create_group(user=owner, name="Flatmates", display_name="Aman", payment_mode="demo")


def test_create_and_list(client, owner, guest):
    client.force_login(owner)
    assert "Create your first group" in client.get("/groups/", secure=True).text
    assert 'value="Aman"' in client.get("/groups/new/", secure=True).text
    response = client.post("/groups/new/", {"name": " Dinner ", "display_name": " Ace ", "payment_mode": "real"}, secure=True)
    group = Group.objects.get()
    assert response.url == reverse("chat:group_detail", args=[group.pk])
    member = group.memberships.get()
    assert (group.created_by, group.payment_mode, member.user, member.display_name) == (owner, "real", owner, "Ace")
    assert ActivityLog.objects.get(group=group, actor=member).action == "group_created"
    page = client.get(response.url, secure=True).text
    assert "Ace (you)" in page
    assert f'https://testserver/join/{group.invite_token}/' in page
    assert "Dinner" in client.get("/groups/", secure=True).text
    client.force_login(guest)
    assert "Dinner" not in client.get("/groups/", secure=True).text
    assert client.get(response.url, secure=True).status_code == 404


def test_invite_and_repeat_join(client, guest, group):
    url = reverse("chat:join", args=[group.invite_token])
    assert client.get(url, secure=True).url == f"/login/?next={url}"
    client.force_login(guest)
    confirm = client.get(url, secure=True)
    assert "1 member" in confirm.text and 'value="Mira"' in confirm.text
    assert group.memberships.count() == 1
    taken = client.post(url, {"display_name": "aMaN"}, secure=True)
    assert "display_name" in taken.context["form"].errors
    for name in (" Mira ", "Different"):
        assert client.post(url, {"display_name": name}, secure=True).url == reverse("chat:group_detail", args=[group.pk])
    assert group.memberships.get(user=guest).display_name == "Mira"
    assert ActivityLog.objects.filter(action="member_joined").count() == 1
    assert client.get("/join/unknown/", secure=True).status_code == 404


def test_fixed_mode_and_unique_memberships(group, guest, owner):
    with pytest.raises(IntegrityError), transaction.atomic():
        Group.objects.filter(pk=group.pk).update(payment_mode="real")
    for user, name in [(owner, "Another"), (guest, "AMAN")]:
        with pytest.raises(IntegrityError), transaction.atomic():
            Membership.objects.create(group=group, user=user, display_name=name)
    group.refresh_from_db()
    assert group.payment_mode == "demo"


def test_creation_rolls_back_on_invalid_creator_name(owner):
    with pytest.raises(ValidationError):
        create_group(user=owner, name="Flatmates", display_name=" ", payment_mode="demo")
    assert not Group.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_joins_for_last_place(group, guest, owner, client):
    for index in range(MAX_GROUP_MEMBERS - 2):
        user = User.objects.create_user(username=f"member{index}")
        join_group(user=user, token=group.invite_token, display_name=user.username)
    other = User.objects.create_user(username="other")
    start = Barrier(2)

    def attempt(user):
        try:
            start.wait(timeout=10)
            join_group(user=user, token=group.invite_token, display_name=user.username)
            return True
        except GroupFull:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(attempt, [guest, other]))
    assert sorted(outcomes) == [False, True]
    assert group.memberships.count() == MAX_GROUP_MEMBERS
    assert ActivityLog.objects.filter(group=group, action="member_joined").count() == MAX_GROUP_MEMBERS - 1
    assert join_group(user=owner, token=group.invite_token, display_name="Aman").user == owner
    rejected = [guest, other][outcomes.index(False)]
    client.force_login(rejected)
    response = client.post(reverse("chat:join", args=[group.invite_token]), {"display_name": "Guest"}, secure=True)
    assert "12 members" in response.context["form"].non_field_errors()[0]
