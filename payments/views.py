import json
import logging

from django.http import HttpRequest, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from payments.providers import InvalidWebhookSignature, PaymentProviderError, verify_signature
from payments.services import record_webhook_event

logger = logging.getLogger(__name__)

MAX_EVENT_ID_LENGTH = 100
MAX_EVENT_TYPE_LENGTH = 100


def _reject_invalid_json_constant(constant: str) -> None:
    raise ValueError(f"Non-standard JSON constant {constant!r} is not supported.")


@csrf_exempt
@require_POST
def razorpay_webhook(request: HttpRequest) -> HttpResponse:
    """Verify and idempotently record an incoming Razorpay webhook delivery."""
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

    _, created = record_webhook_event(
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
    return HttpResponse(status=200)
