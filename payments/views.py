import json
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from chat.models import Group
from chat.selectors import get_membership_or_404
from expenses.models import ExpenseShare
from payments.providers import InvalidWebhookSignature, PaymentProviderError, verify_signature
from payments.services import (
    PaymentLinkError,
    create_share_payment_link,
    process_payment_link_event,
    record_webhook_event,
    sync_share_payment_status,
)

logger = logging.getLogger(__name__)

MAX_EVENT_ID_LENGTH = 100
MAX_EVENT_TYPE_LENGTH = 100


def _reject_invalid_json_constant(constant: str) -> None:
    raise ValueError(f"Non-standard JSON constant {constant!r} is not supported.")


@csrf_exempt
@require_POST
def razorpay_webhook(request: HttpRequest) -> HttpResponse:
    """Verify, store, and idempotently process an incoming Razorpay webhook delivery."""
    try:
        raw_body = request.body.decode("utf-8")
    except UnicodeDecodeError:
        logger.warning("Rejected Razorpay webhook with non-UTF-8 request body.")
        return HttpResponse(status=400)

    signature = request.headers.get("X-Razorpay-Signature", "").strip()
    if not signature:
        logger.warning("Rejected Razorpay webhook missing X-Razorpay-Signature.")
        return HttpResponse(status=400)

    try:
        verify_signature(raw_body, signature)
    except InvalidWebhookSignature:
        logger.warning("Rejected Razorpay webhook with invalid signature.")
        return HttpResponse(status=400)
    except PaymentProviderError:
        logger.error("Razorpay webhook could not be verified due to webhook configuration.")
        return HttpResponse(status=500)

    event_id = request.headers.get("X-Razorpay-Event-Id", "").strip()
    if not event_id or len(event_id) > MAX_EVENT_ID_LENGTH:
        logger.warning("Rejected verified Razorpay webhook with missing or oversized event ID.")
        return HttpResponse(status=400)

    try:
        payload = json.loads(raw_body, parse_constant=_reject_invalid_json_constant)
    except ValueError:
        logger.warning("Rejected verified Razorpay webhook with invalid JSON payload.")
        return HttpResponse(status=400)

    if not isinstance(payload, dict):
        logger.warning("Rejected verified Razorpay webhook with non-object JSON payload.")
        return HttpResponse(status=400)

    raw_event = payload.get("event")
    event_type = (
        raw_event.strip()[:MAX_EVENT_TYPE_LENGTH] if isinstance(raw_event, str) else ""
    ) or "unknown"

    event, created = record_webhook_event(
        event_id=event_id,
        event_type=event_type,
        payload=payload,
    )
    logger.info(
        "Recorded Razorpay webhook event_id=%s event_type=%s created=%s",
        event_id,
        event_type,
        created,
    )
    try:
        process_payment_link_event(event=event)
    except Exception:
        logger.exception("Failed processing Razorpay webhook event_id=%s", event_id)
        return HttpResponse(status=500)
    return HttpResponse(status=200)


@login_required
@require_POST
def share_pay_razorpay(request: HttpRequest, group_id: int, share_id: int) -> HttpResponse:
    """Create or reuse a Razorpay demo payment link for the logged-in debtor's share."""
    member = get_membership_or_404(request.user, group_id)
    share = get_object_or_404(
        ExpenseShare.objects.select_related("expense__group", "member"),
        pk=share_id,
        expense__group=member.group,
    )
    if share.member_id != member.pk:
        return HttpResponseForbidden("You can only pay your own share.", content_type="text/plain")
    if member.group.payment_mode != Group.PaymentMode.DEMO:
        return HttpResponseBadRequest(
            "Razorpay demo payments are only available in demo groups.",
            content_type="text/plain",
        )

    try:
        share = create_share_payment_link(
            share=share,
            callback_base_url=request.build_absolute_uri("/").rstrip("/"),
        )
    except PaymentProviderError:
        messages.error(request, "Could not start Razorpay checkout right now. Please try again.")
        return redirect("expenses:dashboard", group_id=member.group_id)
    except PaymentLinkError as exc:
        messages.error(request, str(exc))
        return redirect("expenses:dashboard", group_id=member.group_id)

    return redirect(share.razorpay_link_url)


@login_required
@require_GET
def share_pay_return(request: HttpRequest, share_id: int) -> HttpResponse:
    """Verify Razorpay payment status server-side after checkout return without trusting query params."""
    share = get_object_or_404(
        ExpenseShare.objects.select_related("expense__group", "member"),
        pk=share_id,
        member__user=request.user,
    )
    if (
        share.expense.group.payment_mode == Group.PaymentMode.DEMO
        and share.razorpay_link_id
        and share.status != ExpenseShare.Status.PAID
    ):
        try:
            share = sync_share_payment_status(share=share)
        except PaymentProviderError:
            messages.warning(
                request,
                "Could not confirm payment status with Razorpay right now. Your balance has not changed.",
            )
            return redirect("expenses:dashboard", group_id=share.expense.group_id)

    if share.status == ExpenseShare.Status.PAID:
        messages.success(request, "Payment confirmed! Your share is marked as paid.")
    else:
        messages.info(request, "Payment is still pending. Your balance has not changed.")
    return redirect("expenses:dashboard", group_id=share.expense.group_id)


@login_required
@require_POST
def share_check_payment(request: HttpRequest, group_id: int, share_id: int) -> HttpResponse:
    """Re-fetch Razorpay link status server-side for the debtor or expense payer."""
    member = get_membership_or_404(request.user, group_id)
    share = get_object_or_404(
        ExpenseShare.objects.select_related("expense__group", "expense__payer", "member"),
        pk=share_id,
        expense__group=member.group,
    )
    if member.pk not in {share.member_id, share.expense.payer_id}:
        return HttpResponseForbidden(
            "Only the debtor or expense payer can check this payment.",
            content_type="text/plain",
        )
    if member.group.payment_mode != Group.PaymentMode.DEMO:
        return HttpResponseBadRequest(
            "Razorpay payment checks are only available in demo groups.",
            content_type="text/plain",
        )

    try:
        share = sync_share_payment_status(share=share)
    except PaymentProviderError:
        messages.warning(
            request,
            "Could not confirm payment status with Razorpay right now. Your balance has not changed.",
        )
        return redirect("expenses:dashboard", group_id=member.group_id)

    if share.status == ExpenseShare.Status.PAID:
        messages.success(request, "Payment confirmed! Share is marked as paid.")
    else:
        messages.info(request, "Payment is still pending. Balance is unchanged.")
    return redirect("expenses:dashboard", group_id=member.group_id)
