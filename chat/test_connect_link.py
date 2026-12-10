from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.urls import reverse
import pytest

from accounts.models import User
from chat.models import Conversation
from chat.services import DIRECT_CHAT_HOURLY_LIMIT, open_direct_chat_via_token

pytestmark = pytest.mark.django_db


def test_connect_link_flow_self_unknown_anonymous_signup_and_regenerate(client):
    alice = User.objects.create_user(username="link_alice", first_name="Alice", password="password-12345")
    bob = User.objects.create_user(username="link_bob", first_name="Bob", password="password-12345")
    assert alice.connect_token
    assert bob.connect_token
    assert alice.connect_token != bob.connect_token

    alice_url = reverse("chat:connect_link", args=[alice.connect_token])

    # Unknown token returns 404 when signed in.
    client.force_login(bob)
    assert client.get(reverse("chat:connect_link", args=["nonexistent-token-xyz"]), secure=True).status_code == 404

    # Opening your own link redirects to /chats/ without creating a conversation.
    client.force_login(alice)
    own_resp = client.get(alice_url, secure=True)
    assert own_resp.status_code == 302
    assert own_resp.url == reverse("chat:chat_list")
    assert Conversation.objects.filter(kind=Conversation.Kind.DIRECT).count() == 0

    # Signed-out user -> redirected to login with next, preserves next to signup, and lands in DM after signup!
    client.logout()
    anon_resp = client.get(alice_url, secure=True)
    assert anon_resp.status_code == 302
    assert anon_resp.url == f"{reverse('login')}?next={alice_url}"

    signup_resp = client.post(
        reverse("signup"),
        {
            "first_name": "Cara",
            "username": "link_cara",
            "password1": "fictitious-cabin-82",
            "password2": "fictitious-cabin-82",
            "next": alice_url,
        },
        secure=True,
    )
    assert signup_resp.status_code == 302
    assert signup_resp.url == alice_url

    follow = client.get(alice_url, secure=True)
    cara = User.objects.get(username="link_cara")
    dm_ac = Conversation.objects.get(kind=Conversation.Kind.DIRECT)
    assert set(dm_ac.members.values_list("user_id", flat=True)) == {alice.pk, cara.pk}
    assert follow.status_code == 302
    assert follow.url == reverse("chat:chat_detail", args=[dm_ac.pk])

    # /me/chat-link/ shows token link and regenerates it cleanly, invalidating old token while keeping existing DM.
    client.force_login(alice)
    old_token = alice.connect_token
    my_link_page = client.get(reverse("chat:my_chat_link"), secure=True)
    assert my_link_page.status_code == 200
    assert old_token in my_link_page.text

    regen = client.post(reverse("chat:my_chat_link"), secure=True)
    assert regen.status_code == 302
    alice.refresh_from_db()
    assert alice.connect_token != old_token

    client.force_login(bob)
    assert client.get(reverse("chat:connect_link", args=[old_token]), secure=True).status_code == 404

    # Existing DM with Cara remains open and reachable.
    client.force_login(cara)
    assert client.get(reverse("chat:chat_detail", args=[dm_ac.pk]), secure=True).status_code == 200


def test_connect_link_rate_limits_new_creations_but_allows_existing_dms(client):
    opener = User.objects.create_user(username="rate_opener", first_name="Opener")
    targets = [
        User.objects.create_user(username=f"rate_target_{i}", first_name=f"T{i}")
        for i in range(DIRECT_CHAT_HOURLY_LIMIT + 1)
    ]

    client.force_login(opener)
    for target in targets[:DIRECT_CHAT_HOURLY_LIMIT]:
        resp = client.get(reverse("chat:connect_link", args=[target.connect_token]), secure=True)
        assert resp.status_code == 302

    # 11th new direct conversation creation hits HTTP 429 Too Many Requests.
    extra_target = targets[-1]
    blocked = client.get(reverse("chat:connect_link", args=[extra_target.connect_token]), secure=True)
    assert blocked.status_code == 429

    # Re-opening an already-existing DM via link does NOT hit the creation cap.
    existing_target = targets[0]
    reopen = client.get(reverse("chat:connect_link", args=[existing_target.connect_token]), secure=True)
    assert reopen.status_code == 302
    conv, created = open_direct_chat_via_token(actor=opener, target=existing_target)
    assert not created
    assert reopen.url == reverse("chat:chat_detail", args=[conv.pk])


@pytest.mark.django_db(transaction=True)
def test_migration_0002_backfills_unique_connect_tokens_for_existing_users():
    executor = MigrationExecutor(connection)
    migrate_from = [("accounts", "0001_initial")]
    executor.migrate(migrate_from)
    try:
        old_apps = executor.loader.project_state(migrate_from).apps
        OldUser = old_apps.get_model("accounts", "User")
        u1 = OldUser.objects.create(username="old_u1", first_name="One")
        u2 = OldUser.objects.create(username="old_u2", first_name="Two")

        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

        migrated_1 = User.objects.get(pk=u1.pk)
        migrated_2 = User.objects.get(pk=u2.pk)
        assert migrated_1.connect_token
        assert migrated_2.connect_token
        assert migrated_1.connect_token != migrated_2.connect_token
    finally:
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
