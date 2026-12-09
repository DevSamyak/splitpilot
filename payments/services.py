from typing import Any

from django.db import transaction

from payments.models import WebhookEvent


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
