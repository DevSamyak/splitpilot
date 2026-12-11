from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from chat.models import Group
from expenses import clock
from expenses.reminders import send_reminders


class Command(BaseCommand):
    help = "Deliver due heads-up, daily overdue, and escalation payment reminders."

    def add_arguments(self, parser):
        parser.add_argument(
            "--group",
            type=int,
            default=None,
            help="Optional group ID to limit reminder checks to one group.",
        )

    def handle(self, *args, **options):
        group = None
        group_id = options.get("group")
        if group_id is not None:
            group = Group.objects.filter(pk=group_id).first()
            if group is None:
                raise CommandError(f"Group #{group_id} does not exist.")

        summary = send_reminders(group=group)
        run_ist = timezone.localtime(timezone.now(), clock.ist_timezone()).strftime("%Y-%m-%d %H:%M:%S IST")
        self.stdout.write(
            self.style.SUCCESS(
                f"[{run_ist}] reminders complete: heads_up={summary.heads_up_sent}, "
                f"overdue={summary.overdue_sent}, escalations={summary.escalations_sent}, "
                f"groups_checked={summary.groups_checked}, simulated_groups={summary.simulated_groups}"
            )
        )
