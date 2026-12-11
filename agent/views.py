from __future__ import annotations

from django.contrib import messages as django_messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect
from django.views.decorators.http import require_POST

from chat.models import Conversation
from chat.selectors import conversation_for_user_or_404
from chat.services import (
    InvalidMessage,
    get_or_create_pilot_conversation,
    mark_conversation_read,
    post_conversation_message,
)
from .graph import is_pilot_invocation, process_pilot_command
from .voice import VoiceTranscriptionError, get_voice_transcriber, validate_audio_upload


def _normalize_pilot_command(transcript: str) -> str:
    cleaned = transcript.strip()
    if not cleaned:
        return ""
    if not is_pilot_invocation(cleaned):
        return f"@pilot {cleaned}"[:500]
    return cleaned[:500]


@login_required
@require_POST
def chat_voice_command(request, conversation_id: int, transcriber=None):
    """Transcribe a voice clip inside a group/direct chat and post/run @pilot safely."""
    conv = conversation_for_user_or_404(request.user, conversation_id)
    if conv.kind == Conversation.Kind.PILOT:
        return pilot_voice_command(request, transcriber=transcriber)

    transcript = (request.POST.get("transcript") or "").strip()
    if not transcript:
        try:
            audio_bytes, mime_type = validate_audio_upload(request.FILES.get("audio"))
            active_transcriber = transcriber or get_voice_transcriber()
            transcript = active_transcriber.transcribe(
                audio_bytes=audio_bytes,
                mime_type=mime_type,
                language_hint=(request.POST.get("language") or "hi-IN").strip(),
            )
        except VoiceTranscriptionError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    mode = (request.POST.get("mode") or "command").strip().lower()
    final_text = _normalize_pilot_command(transcript) if mode == "command" else transcript[:500]
    try:
        sent = post_conversation_message(
            conversation=conv,
            sender=request.user,
            text=final_text,
        )
    except InvalidMessage as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    mark_conversation_read(conversation=conv, user=request.user, up_to_id=sent.pk)
    return JsonResponse(
        {"ok": True, "transcript": final_text, "message_id": sent.pk},
        status=200,
    )


@login_required
@require_POST
def pilot_ask(request, extractor=None):
    """Submit a plain-language command directly from the user's Pilot thread."""
    pilot_conv = get_or_create_pilot_conversation(user=request.user)
    raw_text = (request.POST.get("text") or "").strip()
    if not 1 <= len(raw_text) <= 500 or "\x00" in raw_text:
        if request.headers.get("HX-Request"):
            return HttpResponseBadRequest(
                "Enter a command of 1 to 500 characters for Pilot.",
                content_type="text/plain",
            )
        django_messages.error(request, "Enter a command of 1 to 500 characters for Pilot.")
        return redirect("chat:pilot_thread")

    outcome = process_pilot_command(
        user=request.user,
        conversation=pilot_conv,
        text=_normalize_pilot_command(raw_text),
        extractor=extractor,
    )
    if request.headers.get("HX-Request"):
        return HttpResponse(status=204, headers={"HX-Trigger": "message-sent"})
    if outcome.reply_text:
        django_messages.info(request, outcome.reply_text)
    return redirect("chat:pilot_thread")


@login_required
@require_POST
def pilot_voice_command(request, transcriber=None, extractor=None):
    """Transcribe voice audio in the Pilot thread and run Pilot synchronously."""
    pilot_conv = get_or_create_pilot_conversation(user=request.user)
    transcript = (request.POST.get("transcript") or "").strip()
    if not transcript:
        try:
            audio_bytes, mime_type = validate_audio_upload(request.FILES.get("audio"))
            active_transcriber = transcriber or get_voice_transcriber()
            transcript = active_transcriber.transcribe(
                audio_bytes=audio_bytes,
                mime_type=mime_type,
                language_hint=(request.POST.get("language") or "hi-IN").strip(),
            )
        except VoiceTranscriptionError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    command_text = _normalize_pilot_command(transcript)
    outcome = process_pilot_command(
        user=request.user,
        conversation=pilot_conv,
        text=command_text,
        extractor=extractor,
    )
    return JsonResponse(
        {
            "ok": True,
            "transcript": command_text,
            "status": outcome.status,
            "reply": outcome.reply_text,
            "proposal_id": outcome.proposal_id,
        },
        status=200,
    )
