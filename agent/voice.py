from __future__ import annotations

import logging
from typing import Protocol

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

MAX_VOICE_BYTES = 5 * 1024 * 1024
ALLOWED_AUDIO_MIME_TYPES = {
    "audio/webm",
    "audio/ogg",
    "audio/mp4",
    "audio/mpeg",
    "audio/wav",
    "audio/x-wav",
}


class VoiceTranscriptionError(ValueError):
    """Raised when uploaded voice audio is invalid or transcription fails."""


class VoiceTranscriber(Protocol):
    backend_name: str

    def transcribe(self, *, audio_bytes: bytes, mime_type: str, language_hint: str = "hi-IN") -> str:
        ...


def validate_audio_upload(uploaded_file) -> tuple[bytes, str]:
    if uploaded_file is None:
        raise VoiceTranscriptionError("Record or attach a voice clip first.")
    if uploaded_file.size and uploaded_file.size > MAX_VOICE_BYTES:
        raise VoiceTranscriptionError("Voice clip exceeds the 5 MB limit.")

    content_type = (getattr(uploaded_file, "content_type", "") or "").split(";")[0].strip().lower()
    if content_type not in ALLOWED_AUDIO_MIME_TYPES:
        raise VoiceTranscriptionError("Unsupported audio format. Use browser voice recording (WebM, OGG, MP4, or WAV).")

    raw = uploaded_file.read(MAX_VOICE_BYTES + 1)
    if not raw:
        raise VoiceTranscriptionError("Voice clip is empty.")
    if len(raw) > MAX_VOICE_BYTES:
        raise VoiceTranscriptionError("Voice clip exceeds the 5 MB limit.")
    return raw, content_type


class FakeVoiceTranscriber:
    """Deterministic fake voice transcriber for tests."""

    backend_name = "fake_voice"

    def __init__(self, transcript: str = "", error: Exception | None = None) -> None:
        self.transcript = transcript
        self.error = error

    def transcribe(self, *, audio_bytes: bytes, mime_type: str, language_hint: str = "hi-IN") -> str:
        if self.error is not None:
            raise self.error
        if not self.transcript.strip():
            raise VoiceTranscriptionError("No speech detected in audio clip.")
        return self.transcript.strip()


class SarvamVoiceTranscriber:
    """Bilingual Hindi/Hinglish/English speech-to-text via Sarvam AI REST API."""

    backend_name = "sarvam"
    endpoint = "https://api.sarvam.ai/speech-to-text"

    def transcribe(self, *, audio_bytes: bytes, mime_type: str, language_hint: str = "hi-IN") -> str:
        if not settings.SARVAM_API_KEY:
            raise VoiceTranscriptionError("SARVAM_API_KEY is not configured.")
        ext = mime_type.split("/")[-1].replace("x-", "")
        try:
            resp = requests.post(
                self.endpoint,
                headers={"api-subscription-key": settings.SARVAM_API_KEY},
                data={
                    "model": settings.SARVAM_STT_MODEL,
                    "language_code": language_hint or "unknown",
                },
                files={"file": (f"voice.{ext}", audio_bytes, mime_type)},
                timeout=20,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            logger.warning("Sarvam STT request failed: %s", exc.__class__.__name__)
            raise VoiceTranscriptionError("Voice transcription service unavailable. Try typing your command.") from exc

        transcript = str(payload.get("transcript") or "").strip()
        if not transcript:
            raise VoiceTranscriptionError("Could not hear a clear voice command.")
        return transcript


class GeminiVoiceTranscriber:
    """Multimodal audio transcription fallback using Gemini (`google-genai`)."""

    backend_name = "gemini_voice"

    def transcribe(self, *, audio_bytes: bytes, mime_type: str, language_hint: str = "hi-IN") -> str:
        if not settings.GEMINI_API_KEY:
            raise VoiceTranscriptionError("GEMINI_API_KEY is not configured.")
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=settings.GEMINI_API_KEY)
            response = client.models.generate_content(
                model=settings.GEMINI_MODEL,
                contents=[
                    (
                        "Transcribe this short Indian English / Hindi / Hinglish SplitPilot voice command verbatim "
                        "as plain text without commentary or markdown."
                    ),
                    types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                ],
                config=types.GenerateContentConfig(temperature=0.0),
            )
            transcript = (response.text or "").strip()
            if not transcript:
                raise VoiceTranscriptionError("Could not transcribe the audio clip.")
            return transcript
        except VoiceTranscriptionError:
            raise
        except Exception as exc:
            logger.warning("Gemini voice transcription failed: %s", exc.__class__.__name__)
            raise VoiceTranscriptionError("Could not transcribe voice audio right now.") from exc


def get_voice_transcriber() -> VoiceTranscriber:
    if settings.SARVAM_API_KEY:
        return SarvamVoiceTranscriber()
    if settings.GEMINI_API_KEY:
        return GeminiVoiceTranscriber()
    raise VoiceTranscriptionError(
        "Voice transcription API key is not configured on the server. "
        "Use live browser dictation or set SARVAM_API_KEY / GEMINI_API_KEY."
    )
