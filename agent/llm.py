from __future__ import annotations

import logging
import re
from typing import Literal, Protocol

from django.conf import settings
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class AgentExtractionError(ValueError):
    """Raised when the structured extractor fails or returns unusable output."""


class ExtractedCommand(BaseModel):
    intent: Literal["create_expense", "pay_share", "set_reminder", "unknown"] = "unknown"
    title: str = ""
    amount_text: str = ""
    per_person: bool = False
    participant_names: list[str] = Field(default_factory=list)
    excludes_payer: bool = False
    deadline_text: str = ""
    heads_up_minutes: int | None = None
    response_minutes: int | None = None
    ask_consent: bool = True
    target_title: str = ""
    payee_name: str = ""
    preferred_method: Literal["", "razorpay_demo", "upi_app", "screenshot"] = ""
    clarification_needed: str = ""


class TextExtractor(Protocol):
    backend_name: str

    def extract(self, *, text: str, member_names: list[str]) -> ExtractedCommand:
        ...


class FakeTextExtractor:
    """Deterministic fake extractor for tests and offline validation."""

    backend_name = "fake"

    def __init__(self, responses: dict[str, ExtractedCommand | Exception] | None = None) -> None:
        self.responses = responses or {}

    def extract(self, *, text: str, member_names: list[str]) -> ExtractedCommand:
        cleaned = (text or "").strip()
        if cleaned in self.responses:
            result = self.responses[cleaned]
            if isinstance(result, Exception):
                raise result
            return result
        return RuleBasedHinglishExtractor().extract(text=text, member_names=member_names)


class RuleBasedHinglishExtractor:
    """Deterministic fallback parser for common English and Hinglish expense, pay, and reminder prompts."""

    backend_name = "rules"

    def extract(self, *, text: str, member_names: list[str]) -> ExtractedCommand:
        cleaned = re.sub(r"^(?:@pilot|hey\s+pilot|pilot)\s*[:,]?\s*", "", (text or "").strip(), flags=re.I)
        lower = cleaned.lower()

        # Check reminder adjustment intent
        rem_match = re.search(
            r"\b(?:remind(?:er)?|alert|notify|yaad\s*dila(?:na|o)?)\b.*?(\d{1,4})\s*(min|mins|minute|minutes|hr|hrs|hour|hours)",
            lower,
        )
        if rem_match and not re.search(r"\b(paid|payed|kharch|spent|split|diya)\b", lower):
            qty = int(rem_match.group(1))
            unit = rem_match.group(2)
            minutes = qty * 60 if unit.startswith(("hr", "hour")) else qty
            title_hint = self._extract_title_hint(cleaned)
            return ExtractedCommand(
                intent="set_reminder",
                target_title=title_hint,
                heads_up_minutes=minutes,
            )

        # Check pay intent (without expense creation verbs like "i paid")
        if re.search(r"\b(pay|bhej|chukao|settle)\b", lower) and not re.search(
            r"\b(i\s+paid|maine\s+paid|maine\s+diya|split\s+between|splitters)\b", lower
        ):
            method: Literal["", "razorpay_demo", "upi_app", "screenshot"] = ""
            if "razorpay" in lower or "demo" in lower or "card" in lower:
                method = "razorpay_demo"
            elif "upi" in lower or "gpay" in lower or "phonepe" in lower or "paytm" in lower:
                method = "upi_app"
            elif "screenshot" in lower or "proof" in lower:
                method = "screenshot"

            payee_name = ""
            for name in member_names:
                if re.search(rf"\b{re.escape(name.lower())}\b", lower):
                    payee_name = name
                    break
            return ExtractedCommand(
                intent="pay_share",
                target_title=self._extract_title_hint(cleaned),
                payee_name=payee_name,
                preferred_method=method,
            )

        # Expense creation intent
        amt_match = re.search(
            r"(?:₹|rs\.?|inr)\s*(\d[\d,]*(?:\.\d{1,2})?)"
            r"|\b(?:paid|spent|for|rupees?|rs|kharch|diya|maine)\s+(\d[\d,]*(?:\.\d{1,2})?)\b"
            r"|\b(\d[\d,]*(?:\.\d{1,2})?)\s+(?:diya|kharch|rupaye|rupees?|rs)\b",
            lower,
        )
        if amt_match or re.search(r"\b(paid|split|splitters|expense|kharch|diya)\b", lower):
            amount_text = (amt_match.group(1) or amt_match.group(2) or amt_match.group(3)) if amt_match else ""
            per_person = bool(re.search(r"\b(each|per\s+person|per\s+head|har\s+ek)\b", lower))
            excludes_payer = bool(
                re.search(
                    r"\b(exclud(?:e|ing)\s+me|not\s+including\s+me|only\s+for\s+them|mere\s+bina|without\s+me)\b",
                    lower,
                )
            )
            matched_names: list[str] = []
            for candidate in member_names:
                if re.search(rf"\b{re.escape(candidate)}\b", cleaned, flags=re.IGNORECASE):
                    if candidate not in matched_names:
                        matched_names.append(candidate)

            # Fallback regex names after "split between / splitters / for" if caller wants resolve() to report unknowns
            if not matched_names:
                list_match = re.search(
                    r"(?:split(?:ters)?(?:\s+between|\s+were|\s+are)?|between)\s+([^,.]+?)(?:\s+(?:deadline|due|by|remind|respond|before)|$)",
                    cleaned,
                    flags=re.IGNORECASE,
                )
                if list_match:
                    raw_names = re.split(r"\s*(?:,|&|\band\b|\baur\b)\s*", list_match.group(1).strip())
                    matched_names = [n.strip() for n in raw_names if n.strip()]

            title_match = re.search(
                r"\bfor\s+([a-zA-Z0-9][a-zA-Z0-9\s\-]{1,60}?)(?:\s+(?:split|between|with|deadline|due|by|remind|before)|,|$)",
                cleaned,
                flags=re.IGNORECASE,
            )
            if not title_match:
                title_match = re.search(
                    r"\b(?:diya|kharch|paid)\s+([a-zA-Z0-9][a-zA-Z0-9\s\-]{1,40}?)\s+ke\s+liye\b",
                    cleaned,
                    flags=re.IGNORECASE,
                )
            title = title_match.group(1).strip() if title_match else ""
            if not title or re.fullmatch(r"[\d,.\s]+", title):
                title = "Shared expense"

            deadline_text = ""
            dl_match = re.search(
                r"\b(?:deadline|due(?:\s+by)?|by)\s+([^,.]+?)(?:\s+(?:remind|respond|response)|$)",
                cleaned,
                flags=re.IGNORECASE,
            )
            if dl_match:
                deadline_text = dl_match.group(1).strip()
            else:
                # Try bare today/tomorrow/tonight/time
                bare_dl = re.search(
                    r"\b((?:today|tomorrow|tonight|kal|aaj|in\s+\d+\s*(?:hours?|hrs?|mins?|minutes?))(?:\s+(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm|baje)?)?)\b",
                    cleaned,
                    flags=re.IGNORECASE,
                )
                if bare_dl:
                    deadline_text = bare_dl.group(1).strip()

            heads_up = None
            hu_match = re.search(
                r"\bremind(?:er)?\s+(?:me\s+)?(\d{1,4})\s*(min|mins|minute|minutes|hr|hrs|hour|hours)\s+before\b",
                lower,
            )
            if hu_match:
                qty = int(hu_match.group(1))
                heads_up = qty * 60 if hu_match.group(2).startswith(("hr", "hour")) else qty

            resp_mins = None
            resp_match = re.search(
                r"\b(?:respond|reply|confirm)\s+(?:in|within)\s+(\d{1,3})\s*(min|mins|minute|minutes)\b",
                lower,
            )
            if resp_match:
                resp_mins = int(resp_match.group(1))

            ask_consent = not bool(re.search(r"\b(no\s+consent|direct(?:ly)?|without\s+asking)\b", lower))

            return ExtractedCommand(
                intent="create_expense",
                title=title[:100],
                amount_text=amount_text,
                per_person=per_person,
                participant_names=matched_names,
                excludes_payer=excludes_payer,
                deadline_text=deadline_text,
                heads_up_minutes=heads_up,
                response_minutes=resp_mins,
                ask_consent=ask_consent,
            )

        return ExtractedCommand(
            intent="unknown",
            clarification_needed=(
                "Try saying: '@pilot I paid ₹600 for dinner, splitters Aman and Kabir, deadline tomorrow 6pm' "
                "or '@pilot remind me 20 minutes before deadline'."
            ),
        )

    @staticmethod
    def _extract_title_hint(cleaned: str) -> str:
        match = re.search(
            r"\b(?:for|on|my)\s+([a-zA-Z0-9][a-zA-Z0-9\s\-]{1,40}?)(?:\s+(?:share|expense|deadline|before|bill)|$)",
            cleaned,
            flags=re.IGNORECASE,
        )
        if not match:
            return ""
        candidate = match.group(1).strip()
        if candidate.lower() in {"share", "expense", "deadline", "bill"}:
            return ""
        return candidate[:60]


class GeminiTextExtractor:
    """Structured command extraction backed by Google Gemini (`google-genai`)."""

    backend_name = "gemini"

    def extract(self, *, text: str, member_names: list[str]) -> ExtractedCommand:
        if not settings.GEMINI_API_KEY:
            raise AgentExtractionError("GEMINI_API_KEY is not configured.")
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=settings.GEMINI_API_KEY)
            prompt = (
                "You extract structured SplitPilot expense, payment, or reminder commands from English, Hindi, or Hinglish text.\n"
                "NEVER invent amounts or do arithmetic; copy numeric amounts as amount_text.\n"
                f"Known group member names: {', '.join(member_names) if member_names else 'none'}.\n"
                f"User command: {text}"
            )
            response = client.models.generate_content(
                model=settings.GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=ExtractedCommand,
                    temperature=0.0,
                ),
            )
            raw_json = (response.text or "").strip()
            if not raw_json:
                raise AgentExtractionError("Gemini returned an empty extraction response.")
            return ExtractedCommand.model_validate_json(raw_json)
        except AgentExtractionError:
            raise
        except Exception as exc:
            logger.warning("Gemini extraction failed: %s", exc.__class__.__name__)
            raise AgentExtractionError("Pilot could not parse that message right now.") from exc


def get_text_extractor() -> TextExtractor:
    if settings.GEMINI_API_KEY:
        return GeminiTextExtractor()
    return RuleBasedHinglishExtractor()
