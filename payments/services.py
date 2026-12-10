import logging
from typing import Any

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from chat.models import ActivityLog, Group
from expenses.models import Expense, ExpenseShare
from expenses.services import mark_share_paid
from payments.models import WebhookEvent
from payments.providers import PaymentProviderError, RazorpayProvider, get_payment_provider

logger = logging.getLogger(__name__)


class PaymentLinkError(ValueError):
    """Raised when a share cannot create, cancel, or settle a Razorpay payment link."""


@transaction.atomic
def record_webhook_event(
    *,
    event_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> tuple[WebhookEvent, bool]:
    """Store a verified webhook event once and report whether it was newly created."""
    clean_event_id = event_id.strip()
    if not clean_event_id:
        raise ValueError("Webhook event_id must not be blank.")
    clean_event_type = event_type.strip() or "unknown"

    # Django's get_or_create uses a savepoint so a concurrent unique-key conflict
    # falls back cleanly without poisoning the surrounding PostgreSQL transaction.
    event, created = WebhookEvent.objects.get_or_create(
        provider_event_id=clean_event_id,
        defaults={
            "event_type": clean_event_type,
            "payload": payload,
        },
    )
    return event, created


@transaction.atomic
def create_share_payment_link(
    *,
    share: ExpenseShare,
    provider: RazorpayProvider | None = None,
    callback_base_url: str | None = None,
) -> ExpenseShare:
    """Create or reuse a Razorpay Test Mode payment link for a pending demo share."""
    group_id = Expense.objects.values_list("group_id", flat=True).get(pk=share.expense_id)
    locked_group = Group.objects.select_for_update().get(pk=group_id)
    locked_expense = (
        Expense.objects.select_for_update()
        .select_related("group", "payer")
        .get(pk=share.expense_id, group=locked_group)
    )
    locked_share = (
        ExpenseShare.objects.select_for_update()
        .select_related("member", "expense", "expense__group", "expense__payer")
        .get(pk=share.pk, expense=locked_expense)
    )

    if locked_group.payment_mode != Group.PaymentMode.DEMO:
        raise PaymentLinkError("Razorpay payment links are only available in demo groups.")
    if locked_expense.status != Expense.Status.OPEN:
        raise PaymentLinkError("Payment links can only be created for open expenses.")
    if locked_share.status != ExpenseShare.Status.PENDING:
        raise PaymentLinkError("Payment links can only be created for pending shares.")

    if locked_share.razorpay_link_id and locked_share.razorpay_link_url:
        return locked_share

    base_url = (settings.PUBLIC_BASE_URL or callback_base_url or "").strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise PaymentLinkError("A valid public base URL is required to create a payment link.")
    callback_url = f"{base_url}{reverse('share_pay_return', args=[locked_share.pk])}"

    active_provider = provider or get_payment_provider()
    link_id, short_url = active_provider.create_link(
        amount_paise=locked_share.amount_paise,
        reference_id=f"sp-{locked_share.pk}",
        description=locked_expense.title,
        callback_url=callback_url,
    )

    locked_share.razorpay_link_id = link_id
    locked_share.razorpay_link_url = short_url
    locked_share.full_clean()
    locked_share.save(update_fields=["razorpay_link_id", "razorpay_link_url"])

    ActivityLog.objects.create(
        group=locked_group,
        actor=locked_share.member,
        action="payment_link_created",
        details={
            "expense_id": locked_expense.pk,
            "share_id": locked_share.pk,
            "link_id": link_id,
        },
    )
    return locked_share


@transaction.atomic
def cancel_share_payment_link(
    *,
    share: ExpenseShare,
    provider: RazorpayProvider | None = None,
    ignore_provider_error: bool = False,
) -> ExpenseShare:
    """Cancel an active Razorpay payment link on a share and clear local link fields."""
    group_id = Expense.objects.values_list("group_id", flat=True).get(pk=share.expense_id)
    locked_group = Group.objects.select_for_update().get(pk=group_id)
    locked_expense = (
        Expense.objects.select_for_update()
        .select_related("group", "payer")
        .get(pk=share.expense_id, group=locked_group)
    )
    locked_share = (
        ExpenseShare.objects.select_for_update()
        .select_related("member")
        .get(pk=share.pk, expense=locked_expense)
    )

    link_id = locked_share.razorpay_link_id.strip()
    if not link_id:
        return locked_share

    active_provider = provider or get_payment_provider()
    try:
        active_provider.cancel_link(link_id)
    except PaymentProviderError:
        if not ignore_provider_error:
            raise
        logger.warning(
            "Failed cancelling Razorpay link_id=%s for share_id=%s; clearing local link fields.",
            link_id,
            locked_share.pk,
        )

    locked_share.razorpay_link_id = ""
    locked_share.razorpay_link_url = ""
    locked_share.full_clean()
    locked_share.save(update_fields=["razorpay_link_id", "razorpay_link_url"])

    ActivityLog.objects.create(
        group=locked_group,
        actor=None,
        action="payment_link_cancelled",
        details={
            "expense_id": locked_expense.pk,
            "share_id": locked_share.pk,
            "link_id": link_id,
        },
    )
    return locked_share


def _is_exact_int(value: Any, expected: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == expected


def _verify_and_settle_locked_share(
    *,
    locked_group: Group,
    locked_expense: Expense,
    locked_share: ExpenseShare,
    link_entity: Any,
    payment_entity: Any,
) -> bool:
    """Verify Razorpay settlement invariants under Group->Expense->ExpenseShare lock."""
    if locked_group.payment_mode != Group.PaymentMode.DEMO:
        return False
    if locked_expense.status == Expense.Status.CANCELLED:
        return False
    if locked_share.status == ExpenseShare.Status.WAIVED:
        return False
    if not isinstance(link_entity, dict):
        return False

    link_id = link_entity.get("id")
    if (
        not isinstance(link_id, str)
        or not link_id
        or not locked_share.razorpay_link_id
        or link_id != locked_share.razorpay_link_id
    ):
        return False

    reference_id = link_entity.get("reference_id")
    if not isinstance(reference_id, str) or reference_id != f"sp-{locked_share.pk}":
        return False

    link_status = link_entity.get("status")
    if not isinstance(link_status, str) or link_status.strip().lower() != "paid":
        return False

    link_currency = link_entity.get("currency")
    if not isinstance(link_currency, str) or link_currency.strip().upper() != "INR":
        return False

    if not _is_exact_int(link_entity.get("amount"), locked_share.amount_paise):
        return False

    if "amount_paid" in link_entity and not _is_exact_int(
        link_entity.get("amount_paid"), locked_share.amount_paise
    ):
        return False

    if payment_entity is not None:
        if not isinstance(payment_entity, dict):
            return False
        if not _is_exact_int(payment_entity.get("amount"), locked_share.amount_paise):
            return False
        pay_currency = payment_entity.get("currency")
        if not isinstance(pay_currency, str) or pay_currency.strip().upper() != "INR":
            return False
        pay_status = payment_entity.get("status")
        if pay_status is not None and (
            not isinstance(pay_status, str) or pay_status.strip().lower() != "captured"
        ):
            return False

    if locked_share.status == ExpenseShare.Status.PAID:
        return locked_share.paid_via == ExpenseShare.PaidVia.RAZORPAY

    mark_share_paid(share=locked_share, via=ExpenseShare.PaidVia.RAZORPAY, actor=None)
    return True


@transaction.atomic
def process_payment_link_event(*, event: WebhookEvent) -> bool:
    """Idempotently verify and settle a demo share from a stored payment_link.paid webhook."""
    locked_event = WebhookEvent.objects.select_for_update().get(pk=event.pk)
    if locked_event.processed_at is not None:
        return True
    if locked_event.event_type != "payment_link.paid":
        return False

    payload_obj = locked_event.payload.get("payload") if isinstance(locked_event.payload, dict) else None
    if not isinstance(payload_obj, dict):
        return False

    link_wrapper = payload_obj.get("payment_link")
    if not isinstance(link_wrapper, dict):
        return False
    link_entity = link_wrapper.get("entity")

    if "payment" in payload_obj:
        payment_wrapper = payload_obj["payment"]
        if not isinstance(payment_wrapper, dict):
            return False
        payment_entity = payment_wrapper.get("entity")
    else:
        payment_entity = None

    if not isinstance(link_entity, dict):
        return False
    link_id = link_entity.get("id")
    reference_id = link_entity.get("reference_id")
    if (
        not isinstance(link_id, str)
        or not link_id
        or not isinstance(reference_id, str)
        or not reference_id
    ):
        return False

    candidate = ExpenseShare.objects.select_related("expense").filter(razorpay_link_id=link_id).first()
    if candidate is None or reference_id != f"sp-{candidate.pk}":
        logger.warning(
            "Ignored payment_link.paid event_id=%s due to unknown or mismatched link/reference.",
            locked_event.provider_event_id,
        )
        return False

    try:
        locked_group = Group.objects.select_for_update().get(pk=candidate.expense.group_id)
        locked_expense = (
            Expense.objects.select_for_update()
            .select_related("group", "payer")
            .get(pk=candidate.expense_id, group=locked_group)
        )
        locked_share = (
            ExpenseShare.objects.select_for_update()
            .select_related("member", "expense", "expense__group", "expense__payer")
            .get(pk=candidate.pk, expense=locked_expense)
        )
    except (Group.DoesNotExist, Expense.DoesNotExist, ExpenseShare.DoesNotExist):
        return False

    settled = _verify_and_settle_locked_share(
        locked_group=locked_group,
        locked_expense=locked_expense,
        locked_share=locked_share,
        link_entity=link_entity,
        payment_entity=payment_entity,
    )
    if not settled:
        return False

    locked_event.processed_at = timezone.now()
    locked_event.full_clean()
    locked_event.save(update_fields=["processed_at"])
    return True


def sync_share_payment_status(
    *,
    share: ExpenseShare,
    provider: RazorpayProvider | None = None,
) -> ExpenseShare:
    """Fetch Razorpay link status outside DB locks and settle the share if verified paid."""
    fresh = (
        ExpenseShare.objects.select_related("expense", "expense__group", "member")
        .get(pk=share.pk)
    )
    if (
        fresh.expense.group.payment_mode != Group.PaymentMode.DEMO
        or fresh.expense.status == Expense.Status.CANCELLED
        or fresh.status in {ExpenseShare.Status.PAID, ExpenseShare.Status.WAIVED}
        or not fresh.razorpay_link_id
    ):
        return fresh

    active_provider = provider or get_payment_provider()
    link_data = active_provider.fetch_link(fresh.razorpay_link_id)

    with transaction.atomic():
        locked_group = Group.objects.select_for_update().get(pk=fresh.expense.group_id)
        locked_expense = (
            Expense.objects.select_for_update()
            .select_related("group", "payer")
            .get(pk=fresh.expense_id, group=locked_group)
        )
        locked_share = (
            ExpenseShare.objects.select_for_update()
            .select_related("member", "expense", "expense__group", "expense__payer")
            .get(pk=fresh.pk, expense=locked_expense)
        )
        _verify_and_settle_locked_share(
            locked_group=locked_group,
            locked_expense=locked_expense,
            locked_share=locked_share,
            link_entity=link_data,
            payment_entity=None,
        )
        locked_share.refresh_from_db()
        return locked_share
