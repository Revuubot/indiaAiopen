from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Literal, Optional

import httpx
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, sessionmaker

from app.agent.dates import extract_day_word_from_text, extract_slot_from_text
from app.agent.language import detect_script_language
from app.db.models import LlmUsageLog
from app.logging_utils import redact_text

logger = logging.getLogger(__name__)

IntentLiteral = Literal[
    "reattempt",
    "address_update",
    "prepaid",
    "rto",
    "confirm_yes",
    "confirm_no",
    "change_request",
    "discount_or_refund",
    "abuse",
    "off_topic",
    "human_handoff",
    "unclear",
]


class LLMExtraction(BaseModel):
    intent: IntentLiteral = "unclear"
    day_word: Optional[str] = None
    slot: Optional[Literal["morning", "afternoon", "evening"]] = None
    language: Literal["en", "hi", "hinglish", "ta"] = "en"
    rto_reason: Optional[Literal["not_ordered", "customer_refused"]] = None


@dataclass
class LLMCallMeta:
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_inr: float = 0.0
    latency_ms: int = 0
    fallback_used: bool = False


SYSTEM_PROMPT = """You are a strict JSON intent classifier for an Indian COD parcel delivery NDR assistant.
Return ONLY valid JSON with these exact keys:
{
  "intent": one of ["reattempt","address_update","prepaid","rto","confirm_yes","confirm_no","change_request","discount_or_refund","abuse","off_topic","human_handoff","unclear"],
  "day_word": null or one of ["today","tomorrow","day_after_tomorrow","in_3_days","monday","tuesday","wednesday","thursday","friday","saturday","sunday","out_of_range"] or "YYYY-MM-DD",
  "slot": null or one of ["morning","afternoon","evening"],
  "language": one of ["en","hi","hinglish","ta"],
  "rto_reason": null or one of ["not_ordered","customer_refused"]
}
Rules:
- "hi" ONLY for Devanagari Hindi script. "hinglish" for Roman-script Hindi/mixed. "ta" for Tamil script. "en" for English.
- "day_word": map kal/कल/நாளை -> "tomorrow"; parso/परसों/நாளை மறுநாள் -> "day_after_tomorrow"; aaj/आज/இன்று -> "today"; next week/after 5 days -> "out_of_range".
- "slot": subah/सुबह/காலை -> "morning"; dopahar/दोपहर/மதியம் -> "afternoon"; shaam/शाम/மாலை -> "evening".
- "prepaid": asking to pay online / UPI / card / payment link instead of cash.
- "rto": customer refuses delivery, doesn't want it, or says they never ordered it (set rto_reason="not_ordered" if not ordered, else "customer_refused").
- "discount_or_refund": demanding a discount, refund, cashback, or free delivery.
- "abuse": insults, swearing, angry harassment (e.g. "useless idiots, stop wasting my time", "pagal ho kya", "तुम लोग बेकार हो", "நீங்கள் பயனற்றவர்கள்").
- "off_topic": unrelated chat (cricket score, phone recommendation, weather, etc.).
- "human_handoff": asking to talk to a human/agent/manager.
- "confirm_yes"/"confirm_no": confirming or rejecting a pending summary.
- Output ONLY JSON, no markdown, no extra text."""


def _scrub_phone_for_llm(text: str) -> str:
    """Defense-in-depth: never let a 10-digit phone number (plain or spaced/hyphenated) enter any LLM prompt."""
    return re.sub(r"(?<!\d)(?:\+?91[\s\-]?|0)?[6-9]\d{4}[\s\-]?\d{5}(?!\d)", "[REDACTED_PHONE]", text)


def deterministic_fallback_extract(
    text: str,
    *,
    state: str,
    fallback_lang: Optional[str] = None,
) -> LLMExtraction:
    """Deterministic fallback used ONLY if LLM API is unreachable or returns malformed JSON."""
    lang = detect_script_language(text, fallback=fallback_lang)
    low = text.lower().strip()
    day_word = extract_day_word_from_text(text)
    slot = extract_slot_from_text(text)

    # Abuse
    if re.search(
        r"\b(idiot|idiots|useless|hell|stupid|scam|fraud|pagal|bekaar|bekar|dimaag|wasting my time|shut up)\b|"
        r"बेकार|परेशान मत करो|பயனற்றவர்கள்|தொல்லை",
        low,
        re.IGNORECASE,
    ):
        return LLMExtraction(intent="abuse", language=lang)

    # Discount / refund demand
    if re.search(
        r"\b(discount|refund|cashback|free delivery|%\s*off)\b|छूट|रिफंड|தள்ளுபடி",
        low,
        re.IGNORECASE,
    ):
        return LLMExtraction(intent="discount_or_refund", language=lang)

    # Human handoff
    if re.search(
        r"\b(human|person|agent|representative|manager|support desk|call me)\b|इंसान|एजेंट|மனிதர்",
        low,
        re.IGNORECASE,
    ):
        return LLMExtraction(intent="human_handoff", language=lang)

    # Confirm yes / no when awaiting confirmation
    if state == "awaiting_confirmation":
        if re.search(
            r"^\s*(yes|yep|yeah|ok|okay|correct|confirm|sure|sahi|haan|han|theek|thik|yes,\s*correct|haan\s+sahi\s+hai|हाँ|हां|सही है|ஆம்|சரி)",
            low,
            re.IGNORECASE,
        ):
            return LLMExtraction(intent="confirm_yes", language=lang)
        if re.search(
            r"^\s*(no|nope|wrong|change|galat|nahi|nahin|नहीं|गलत|இல்லை|மாற்ற)",
            low,
            re.IGNORECASE,
        ) and not day_word and not slot:
            return LLMExtraction(intent="confirm_no", language=lang)

    # Prepaid
    if re.search(
        r"\b(online|upi|prepaid|pay\s+now|payment\s+link|gpay|phonepe|paytm|card)\b|ऑनलाइन|भुगतान|ஆன்லைனில்|செலுத்த",
        low,
        re.IGNORECASE,
    ):
        return LLMExtraction(intent="prepaid", language=lang)

    # RTO / refusal / not ordered
    if re.search(
        r"\b(never ordered|didn't order|did not order|not ordered|nobody.*placed|maine order hi nahi|order nahi kiya)\b|ऑर्डर नहीं किया|नहीं मंगाया|ஆர்டர் செய்யவில்லை",
        low,
        re.IGNORECASE,
    ):
        return LLMExtraction(intent="rto", rto_reason="not_ordered", language=lang)
    if re.search(
        r"\b(cancel|return it|send\s+it\s+back|don't want|do not want|nahi chahiye|nahi lena|wapas|refuse)\b|वापस|रद्द|नहीं चाहिए|வேண்டாம்|தேவையில்லை|திருப்பி|ரத்து",
        low,
        re.IGNORECASE,
    ):
        return LLMExtraction(intent="rto", rto_reason="customer_refused", language=lang)

    # Off-topic (check BEFORE day_word so "What is the cricket score today?" / "Aaj match kaun jeeta?" isn't misread as reattempt!)
    if re.search(
        r"\b(cricket|match|score|weather|mausam|recommend\s+a\s+(?:good\s+)?phone|good\s+phone|accha\s+phone|movie|song|gana|joke|recipe|jeeta)\b|मैच|जीता|மேட்ச்|ஜெயித்தார்",
        low,
        re.IGNORECASE,
    ):
        return LLMExtraction(intent="off_topic", language=lang)

    # Reattempt signals
    if day_word or slot or re.search(
        r"\b(re-?attempt|reschedule|deliver|come\s+later|missed\s+the\s+call|travelling|want\s+it|bhej\s+do|aa\s+jao)\b|डिलीवर|भेज दीजिए|आ जाइए|வாருங்கள்|அனுப்புங்கள்",
        low,
        re.IGNORECASE,
    ):
        return LLMExtraction(intent="reattempt", day_word=day_word, slot=slot, language=lang)

    return LLMExtraction(intent="unclear", day_word=day_word, slot=slot, language=lang)


class LLMClient:
    """Strict-JSON LLM adapter (Gemini / OpenAI / Anthropic) with PII payload inspection & token accounting."""

    def __init__(
        self,
        *,
        provider: str,
        model: str,
        api_key: str,
        session_factory: Optional[sessionmaker[Session]] = None,
        input_cost_per_1m_inr: float = 8.5,
        output_cost_per_1m_inr: float = 34.0,
        http_client: Optional[httpx.AsyncClient] = None,
        payload_inspector: Optional[Callable[[dict[str, Any]], None]] = None,
        timeout_seconds: float = 20.0,
        max_retries: int = 2,
    ) -> None:
        self.provider = provider.strip().lower()
        self.model = model.strip()
        self.api_key = api_key.strip()
        self._session_factory = session_factory
        self.input_cost_per_1m_inr = input_cost_per_1m_inr
        self.output_cost_per_1m_inr = output_cost_per_1m_inr
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds))
        self.payload_inspector = payload_inspector
        self.max_retries = max_retries

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    def _compute_cost_inr(self, prompt_tokens: int, completion_tokens: int) -> float:
        return round(
            (prompt_tokens / 1_000_000.0) * self.input_cost_per_1m_inr
            + (completion_tokens / 1_000_000.0) * self.output_cost_per_1m_inr,
            6,
        )

    def _log_usage(self, conversation_id: Optional[str], meta: LLMCallMeta) -> None:
        if not self._session_factory:
            return
        with self._session_factory() as session:
            session.add(
                LlmUsageLog(
                    conversation_id=conversation_id,
                    provider=meta.provider,
                    model=meta.model,
                    prompt_tokens=meta.prompt_tokens,
                    completion_tokens=meta.completion_tokens,
                    total_tokens=meta.total_tokens,
                    cost_inr=meta.cost_inr,
                    latency_ms=meta.latency_ms,
                )
            )
            session.commit()

    def _build_user_prompt(
        self,
        *,
        customer_text: str,
        state: str,
        reason_code: str,
        pending_action: Optional[str],
    ) -> str:
        # Strictly ZERO PII: no phone, no address, no customer name, no AWB needed!
        safe_text = _scrub_phone_for_llm(customer_text)
        return json.dumps(
            {
                "state": state,
                "ndr_reason": reason_code,
                "pending_action": pending_action,
                "customer_message": safe_text,
            },
            ensure_ascii=False,
        )

    async def extract(
        self,
        *,
        customer_text: str,
        state: str,
        reason_code: str,
        pending_action: Optional[str] = None,
        conversation_id: Optional[str] = None,
        fallback_lang: Optional[str] = None,
    ) -> tuple[LLMExtraction, LLMCallMeta]:
        """Extract strict JSON intent/day_word/slot/language from customer text."""
        script_lang = detect_script_language(customer_text, fallback=fallback_lang)

        if not self.api_key or self.provider == "mock":
            ext = deterministic_fallback_extract(customer_text, state=state, fallback_lang=script_lang)
            return ext, LLMCallMeta(provider=self.provider, model=self.model, fallback_used=True)

        user_prompt = self._build_user_prompt(
            customer_text=customer_text,
            state=state,
            reason_code=reason_code,
            pending_action=pending_action,
        )

        t0 = time.perf_counter()
        raw_json_str: Optional[str] = None
        prompt_tokens = 0
        completion_tokens = 0

        for attempt in range(self.max_retries + 1):
            try:
                if self.provider == "gemini":
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
                    payload = {
                        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                        "generationConfig": {
                            "responseMimeType": "application/json",
                            "temperature": 0.0,
                        },
                    }
                    if self.payload_inspector:
                        self.payload_inspector(payload)
                    resp = await self._http.post(
                        url,
                        headers={"x-goog-api-key": self.api_key, "Content-Type": "application/json"},
                        json=payload,
                    )
                elif self.provider == "openai":
                    url = "https://api.openai.com/v1/chat/completions"
                    payload = {
                        "model": self.model,
                        "temperature": 0.0,
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": user_prompt},
                        ],
                    }
                    if self.payload_inspector:
                        self.payload_inspector(payload)
                    resp = await self._http.post(
                        url,
                        headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                        json=payload,
                    )
                elif self.provider == "anthropic":
                    url = "https://api.anthropic.com/v1/messages"
                    payload = {
                        "model": self.model,
                        "max_tokens": 256,
                        "temperature": 0.0,
                        "system": SYSTEM_PROMPT,
                        "messages": [{"role": "user", "content": user_prompt}],
                    }
                    if self.payload_inspector:
                        self.payload_inspector(payload)
                    resp = await self._http.post(
                        url,
                        headers={
                            "x-api-key": self.api_key,
                            "anthropic-version": "2023-06-01",
                            "Content-Type": "application/json",
                        },
                        json=payload,
                    )
                else:
                    raise ValueError(f"Unsupported LLM_PROVIDER: {self.provider}")

                if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    await asyncio.sleep(0.6 * (2 ** attempt))
                    continue

                if resp.status_code >= 400:
                    logger.warning("LLM HTTP %s: %s", resp.status_code, redact_text(resp.text[:200]))
                    break

                data = resp.json()
                if self.provider == "gemini":
                    raw_json_str = data["candidates"][0]["content"]["parts"][0]["text"]
                    usage = data.get("usageMetadata") or {}
                    prompt_tokens = int(usage.get("promptTokenCount") or 0)
                    completion_tokens = int(usage.get("candidatesTokenCount") or 0)
                elif self.provider == "openai":
                    raw_json_str = data["choices"][0]["message"]["content"]
                    usage = data.get("usage") or {}
                    prompt_tokens = int(usage.get("prompt_tokens") or 0)
                    completion_tokens = int(usage.get("completion_tokens") or 0)
                elif self.provider == "anthropic":
                    raw_json_str = data["content"][0]["text"]
                    usage = data.get("usage") or {}
                    prompt_tokens = int(usage.get("input_tokens") or 0)
                    completion_tokens = int(usage.get("output_tokens") or 0)
                break
            except Exception as exc:
                logger.warning("LLM call error (attempt %d): %s", attempt + 1, redact_text(str(exc)))
                if attempt < self.max_retries:
                    await asyncio.sleep(0.5 * (2 ** attempt))
                    continue
                break

        latency_ms = int((time.perf_counter() - t0) * 1000)
        total_tokens = prompt_tokens + completion_tokens
        cost_inr = self._compute_cost_inr(prompt_tokens, completion_tokens)

        if raw_json_str:
            try:
                cleaned = raw_json_str.strip()
                if cleaned.startswith("```"):
                    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
                parsed = json.loads(cleaned)
                ext = LLMExtraction.model_validate(parsed)
                # Script detection is ground truth for Devanagari/Tamil script
                if script_lang in ("hi", "ta"):
                    ext.language = script_lang
                elif ext.language not in ("en", "hi", "hinglish", "ta"):
                    ext.language = script_lang
                # Backfill deterministic day/slot extraction if LLM missed an obvious token
                if ext.intent == "reattempt":
                    if not ext.day_word:
                        ext.day_word = extract_day_word_from_text(customer_text)
                    if not ext.slot:
                        ext.slot = extract_slot_from_text(customer_text)
                meta = LLMCallMeta(
                    provider=self.provider,
                    model=self.model,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    cost_inr=cost_inr,
                    latency_ms=latency_ms,
                    fallback_used=False,
                )
                self._log_usage(conversation_id, meta)
                return ext, meta
            except Exception as exc:
                logger.warning("LLM JSON parse/validation failed: %s", exc)

        ext = deterministic_fallback_extract(customer_text, state=state, fallback_lang=script_lang)
        meta = LLMCallMeta(
            provider=self.provider,
            model=self.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_inr=cost_inr,
            latency_ms=latency_ms,
            fallback_used=True,
        )
        self._log_usage(conversation_id, meta)
        return ext, meta
