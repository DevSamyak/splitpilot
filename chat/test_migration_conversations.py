from datetime import datetime
from zoneinfo import ZoneInfo

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
import pytest

from chat.models import Conversation, ConversationMember, Group, Membership, Message
from chat.selectors import group_messages, pilot_inbox, pilot_unread_count

IST = ZoneInfo("Asia/Kolkata")


@pytest.mark.django_db(transaction=True)
def test_migration_0005_backfills_legacy_groups_messages_and_cursors():
    executor = MigrationExecutor(connection)
    migrate_from = [("chat", "0003_pilot_inbox"), ("expenses", "0005_preview_and_notify_tracking")]

    executor.migrate(migrate_from)
    try:
        old_apps = executor.loader.project_state(migrate_from).apps
        UserModel = old_apps.get_model("accounts", "User")
        GroupModel = old_apps.get_model("chat", "Group")
        MembershipModel = old_apps.get_model("chat", "Membership")
        OldMessage = old_apps.get_model("chat", "Message")
        ExpenseModel = old_apps.get_model("expenses", "Expense")
        ShareModel = old_apps.get_model("expenses", "ExpenseShare")

        aman_u = UserModel.objects.create(username="mig5a_aman", first_name="Aman")
        kabir_u = UserModel.objects.create(username="mig5a_kabir", first_name="Kabir")
        riya_u = UserModel.objects.create(username="mig5a_riya", first_name="Riya")

        goa = GroupModel.objects.create(name="Goa", created_by=aman_u, payment_mode="demo")
        flat = GroupModel.objects.create(name="Flat", created_by=kabir_u, payment_mode="real")

        aman_g = MembershipModel.objects.create(group=goa, user=aman_u, display_name="Aman")
        kabir_g = MembershipModel.objects.create(group=goa, user=kabir_u, display_name="Kabir")
        riya_g = MembershipModel.objects.create(group=goa, user=riya_u, display_name="Riya")

        kabir_f = MembershipModel.objects.create(group=flat, user=kabir_u, display_name="Kabir")
        aman_f = MembershipModel.objects.create(group=flat, user=aman_u, display_name="Aman")

        exp = ExpenseModel.objects.create(
            group=goa,
            payer=aman_g,
            title="Boat Dinner",
            total_paise=30_000,
            due_at=datetime(2026, 12, 15, 18, 0, tzinfo=IST),
        )
        share_kabir = ShareModel.objects.create(
            expense=exp,
            member=kabir_g,
            amount_paise=15_000,
            status="pending",
        )
        share_riya = ShareModel.objects.create(
            expense=exp,
            member=riya_g,
            amount_paise=15_000,
            status="pending",
        )

        # Group human messages (recipient IS NULL)
        h_goa_1 = OldMessage.objects.create(group=goa, author=aman_g, recipient=None, kind="text", text="Hey crew")
        h_goa_2 = OldMessage.objects.create(group=goa, author=kabir_g, recipient=None, kind="text", text="Ready")
        h_flat = OldMessage.objects.create(group=flat, author=kabir_f, recipient=None, kind="text", text="Rent due")

        # Debtor Pilot messages that resolve to payer<->debtor direct chats
        req_kabir = OldMessage.objects.create(
            group=goa,
            author=None,
            recipient=kabir_g,
            kind="payment_request",
            payload={"expense_id": exp.pk, "share_id": share_kabir.pk},
            text="Aman requested ₹150 from you",
        )
        rem_riya = OldMessage.objects.create(
            group=goa,
            author=None,
            recipient=riya_g,
            kind="reminder",
            payload={"expense_id": exp.pk, "share_id": share_riya.pk},
            text="Reminder for Riya",
        )
        proof_kabir = OldMessage.objects.create(
            group=goa,
            author=None,
            recipient=kabir_g,
            kind="proof_result",
            payload={"expense_id": exp.pk, "share_id": share_kabir.pk},
            text="Paid via Razorpay (test)",
        )

        # Payer Pilot history & notices -> payer Pilot conversation
        payer_card = OldMessage.objects.create(
            group=goa,
            author=None,
            recipient=aman_g,
            kind="expense_card",
            payload={"expense_id": exp.pk},
            text="Sent requests for Boat Dinner",
        )
        payer_paid = OldMessage.objects.create(
            group=goa,
            author=None,
            recipient=aman_g,
            kind="pilot",
            payload={"event": "share_paid", "expense_id": exp.pk, "share_id": share_kabir.pk},
            text="Kabir paid ₹150",
        )
        flat_note = OldMessage.objects.create(
            group=flat,
            author=None,
            recipient=aman_f,
            kind="pilot",
            payload={},
            text="Flat Pilot note",
        )

        # Unresolvable Pilot messages -> recipient Pilot conversation (never lost, never public)
        riya_note = OldMessage.objects.create(
            group=goa,
            author=None,
            recipient=riya_g,
            kind="pilot",
            payload={},
            text="Generic notice for Riya",
        )
        dangling_req = OldMessage.objects.create(
            group=goa,
            author=None,
            recipient=riya_g,
            kind="payment_request",
            payload={"expense_id": 999999, "share_id": 999999},
            text="Orphaned request preserved",
        )

        aman_g.pilot_last_seen_id = payer_card.pk
        aman_g.save(update_fields=["pilot_last_seen_id"])
        aman_f.pilot_last_seen_id = flat_note.pk
        aman_f.save(update_fields=["pilot_last_seen_id"])
        kabir_f.pilot_last_seen_id = h_flat.pk
        kabir_f.save(update_fields=["pilot_last_seen_id"])

        ids = {
            "goa": goa.pk,
            "flat": flat.pk,
            "aman_u": aman_u.pk,
            "kabir_u": kabir_u.pk,
            "riya_u": riya_u.pk,
            "h_goa": [h_goa_1.pk, h_goa_2.pk],
            "h_flat": [h_flat.pk],
            "req_kabir": req_kabir.pk,
            "share_kabir": share_kabir.pk,
            "rem_riya": rem_riya.pk,
            "proof_kabir": proof_kabir.pk,
            "payer_card": payer_card.pk,
            "payer_paid": payer_paid.pk,
            "flat_note": flat_note.pk,
            "riya_note": riya_note.pk,
            "dangling_req": dangling_req.pk,
        }

        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

        # Every group has one group conversation and exact membership sync.
        goa_obj = Group.objects.get(pk=ids["goa"])
        flat_obj = Group.objects.get(pk=ids["flat"])
        assert Message.objects.filter(group_id=ids["goa"]).count() == 9
        assert Message.objects.filter(group_id=ids["flat"]).count() == 2

        goa_conv = Conversation.objects.get(kind=Conversation.Kind.GROUP, group=goa_obj)
        flat_conv = Conversation.objects.get(kind=Conversation.Kind.GROUP, group=flat_obj)
        assert set(goa_conv.members.values_list("user_id", flat=True)) == {
            ids["aman_u"],
            ids["kabir_u"],
            ids["riya_u"],
        }
        assert set(flat_conv.members.values_list("user_id", flat=True)) == {
            ids["aman_u"],
            ids["kabir_u"],
        }

        # Group conversation messages equal legacy recipient=None messages with sender populated.
        assert [m.pk for m in group_messages(goa_obj)] == ids["h_goa"]
        assert [m.pk for m in group_messages(flat_obj)] == ids["h_flat"]
        assert Message.objects.get(pk=ids["h_goa"][0]).sender_id == ids["aman_u"]
        assert Message.objects.get(pk=ids["h_goa"][1]).sender_id == ids["kabir_u"]

        # Direct chats received debtor payment_request / reminder / proof_result (with sender=None).
        key_ak = f"{min(ids['aman_u'], ids['kabir_u'])}:{max(ids['aman_u'], ids['kabir_u'])}"
        key_ar = f"{min(ids['aman_u'], ids['riya_u'])}:{max(ids['aman_u'], ids['riya_u'])}"
        direct_ak = Conversation.objects.get(kind=Conversation.Kind.DIRECT, direct_key=key_ak)
        direct_ar = Conversation.objects.get(kind=Conversation.Kind.DIRECT, direct_key=key_ar)

        assert set(direct_ak.members.values_list("user_id", flat=True)) == {ids["aman_u"], ids["kabir_u"]}
        assert set(direct_ar.members.values_list("user_id", flat=True)) == {ids["aman_u"], ids["riya_u"]}

        migrated_req_kabir = Message.objects.get(pk=ids["req_kabir"])
        assert migrated_req_kabir.conversation_id == direct_ak.pk
        assert migrated_req_kabir.sender_id is None
        assert migrated_req_kabir.dedupe_key == f"req:{ids['share_kabir']}"
        assert Message.objects.get(pk=ids["proof_kabir"]).conversation_id == direct_ak.pk
        assert Message.objects.get(pk=ids["rem_riya"]).conversation_id == direct_ar.pk

        # Payer messages and unresolvable messages live in their user's Pilot conversation.
        pilot_aman_cm = ConversationMember.objects.get(
            user_id=ids["aman_u"],
            conversation__kind=Conversation.Kind.PILOT,
        )
        pilot_riya_cm = ConversationMember.objects.get(
            user_id=ids["riya_u"],
            conversation__kind=Conversation.Kind.PILOT,
        )
        pilot_kabir_cm = ConversationMember.objects.get(
            user_id=ids["kabir_u"],
            conversation__kind=Conversation.Kind.PILOT,
        )

        assert set(
            Message.objects.filter(conversation=pilot_aman_cm.conversation).values_list("pk", flat=True)
        ) == {ids["payer_card"], ids["payer_paid"], ids["flat_note"]}
        assert set(
            Message.objects.filter(conversation=pilot_riya_cm.conversation).values_list("pk", flat=True)
        ) == {ids["riya_note"], ids["dangling_req"]}

        # pilot_last_seen_id cursors carried across (max across groups for Aman).
        assert pilot_aman_cm.last_read_message_id == ids["flat_note"]
        assert pilot_kabir_cm.last_read_message_id == ids["h_flat"][0]
        assert pilot_riya_cm.last_read_message_id == 0

        # Compatibility Pilot inbox selectors still return expected per-group content & unread count.
        aman_goa_member = Membership.objects.get(group=goa_obj, user_id=ids["aman_u"])
        kabir_goa_member = Membership.objects.get(group=goa_obj, user_id=ids["kabir_u"])
        assert [m.pk for m in pilot_inbox(aman_goa_member)] == [ids["payer_card"], ids["payer_paid"]]
        assert pilot_unread_count(aman_goa_member) == 1
        assert [m.pk for m in pilot_inbox(kabir_goa_member)] == [ids["req_kabir"], ids["proof_kabir"]]
    finally:
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
