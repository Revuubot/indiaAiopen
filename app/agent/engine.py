from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Callable, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.agent import templates
from app.agent.address_parser import (
    contains_address_or_pincode,
    mask_address_for_display,
    parse_address_in_code,
)
from app.agent.brands import get_brand_config
from app.agent.dates import (
    format_date_with_weekday,
    resolve_reattempt_date,
    valid_reattempt_dates,
)
from app.agent.guardrails import enforce_outgoing_guardrail
from app.agent.language import detect_script_language, normalize_language_code
from app.agent.stop_detector import is_opt_out_message
from app.db.models import (
    Conversation,
    Message,
    OptedOutPhone,
    ShipmentEvent,
    utcnow,
)
from app.llm.client import LLMClient
from app.logging_utils import hash_api_key, hash_phone, mask_name, mask_phone
from app.tms.client import TMSClient, WriteResult
from app.tms.poller import ingest_ndr_record

logger = logging.getLogger(__name__)

# Pure unambiguous explicit-confirmation phrases (saves an LLM call while never misreading changes)
_EXPLICIT_YES_RE = re.compile(
    r"^\s*(?:"
    r"yes|yes\s*,?\s*correct|yes\s*,?\s*please|yes\s*,?\s*confirm|yep|yeah|correct|confirm|confirmed|ok|okay|sure|proceed|go\s+ahead|"
    r"haan|han|haan\s*,?\s*sahi\s+hai|han\s*,?\s*sahi\s+hai|haan\s*,?\s*theek\s+hai|sahi\s+hai|theek\s+hai|thik\s+hai|haan\s+ji|"
    r"हाँ|हां|हाँ\s*,?\s*सही\s*है|हां\s*,?\s*सही\s*है|सही\s*है|ठीक\s*है|जी\s*हाँ|"
    r"ஆம்|ஆம்\s*,?\s*சரி|சரி|சரிதான்"
    r")\s*[.!।]*\s*$",
    re.IGNORECASE,
)

_EXPLICIT_NO_RE = re.compile(
    r"^\s*(?:no|nope|nahi|nahin|galat|wrong|change|नहीं|गलत|இல்லை|தவறு|மாற்று)\s*[.!।]*\s*$",
    re.IGNORECASE,
)


@dataclass
class TurnResult:
    conversation_id: str
    state: str
    messages: list[dict[str, str]]
    outcome_action: Optional[str] = None
    write_result: Optional[WriteResult] = None


class ConversationEngine:
    """Deterministic conversation state machine for Dellivery NDR Rescue.

    State transitions:
      opened -> collecting -> awaiting_confirmation -> writing -> resolved | closed | handed_off | opted_out
    """

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        tms_client: TMSClient,
        llm_client: LLMClient,
        desk_contact: str,
        clock: Optional[Callable[[], dt.datetime]] = None,
    ) -> None:
        self._session_factory = session_factory
        self.tms_client = tms_client
        self.llm_client = llm_client
        self.desk_contact = desk_contact
        self._clock = clock or utcnow
        self._conv_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def _valid_dates_summary(self, lang: str) -> str:
        dates = valid_reattempt_dates(self._clock())
        return ", ".join(format_date_with_weekday(d["date"], lang) for d in dates)

    def _is_phone_opted_out(self, session: Session, tenant_key_hash: str, phone_hash: str) -> bool:
        if not phone_hash:
            return False
        row = session.execute(
            select(OptedOutPhone).where(
                OptedOutPhone.tenant_key_hash == tenant_key_hash,
                OptedOutPhone.phone_hash == phone_hash,
            )
        ).scalar_one_or_none()
        return row is not None

    def _add_opt_out_phone(self, session: Session, tenant_key_hash: str, phone_hash: str, awb: str) -> None:
        if not phone_hash:
            return
        if self._is_phone_opted_out(session, tenant_key_hash, phone_hash):
            return
        session.add(
            OptedOutPhone(
                tenant_key_hash=tenant_key_hash,
                phone_hash=phone_hash,
                awb=awb,
            )
        )
        try:
            session.flush()
        except IntegrityError:
            session.rollback()

    def _append_event(
        self,
        session: Session,
        conv: Conversation,
        event_type: str,
        detail: dict[str, Any],
    ) -> None:
        session.add(
            ShipmentEvent(
                tenant_key_hash=conv.tenant_key_hash,
                awb=conv.awb,
                ndr_id=conv.ndr_id,
                event_type=event_type,
                detail=detail,
            )
        )

    def _save_agent_reply(
        self,
        session: Session,
        conv: Conversation,
        raw_text: str,
        lang: str,
        metadata: Optional[dict[str, Any]] = None,
        masked_text_override: Optional[str] = None,
    ) -> str:
        safe_text = enforce_outgoing_guardrail(raw_text, lang)
        now = self._clock()
        session.add(
            Message(
                conversation_id=conv.id,
                sender="agent",
                text=safe_text,
                masked_text=masked_text_override if masked_text_override is not None else safe_text,
                language=lang,
                metadata_json=metadata or {},
                created_at=now,
            )
        )
        conv.last_agent_message_at = now
        return safe_text

    async def open_conversation_for_awb(
        self,
        *,
        awb: str,
        tms_api_key: str,
        ndr_raw: Optional[dict[str, Any]] = None,
    ) -> TurnResult:
        """Open an NDR conversation for `awb` using the tenant's `tms_api_key`."""
        key_hash = hash_api_key(tms_api_key)

        if ndr_raw is None:
            resp = await self.tms_client.list_ndrs(tms_api_key, awb=awb, priority="write")
            items = resp.get("data") or []
            if not items:
                raise ValueError(f"No NDR found for AWB {awb}")
            ndr_raw = items[0]

        # Ingest/dedupe NDR event (never stores raw phone)
        ndr_record, _ = ingest_ndr_record(self._session_factory, tms_api_key, ndr_raw, source="eval")

        customer = ndr_raw.get("customer") or {}
        address = ndr_raw.get("address") or {}
        pref_lang = customer.get("preferred_language")
        phone_hash = hash_phone(customer.get("phone"))
        now = self._clock()

        with self._session_factory() as session:
            brand_cfg = get_brand_config(session, ndr_record.brand)

            # Check tenant-wide STOP suppression across all shipments!
            if self._is_phone_opted_out(session, key_hash, phone_hash):
                conv = Conversation(
                    tenant_key_hash=key_hash,
                    awb=ndr_record.awb,
                    ndr_id=ndr_record.ndr_id,
                    brand=ndr_record.brand,
                    reason_code=ndr_record.reason_code,
                    courier_remark=ndr_record.courier_remark,
                    cod_amount=ndr_record.cod_amount,
                    attempt_no=ndr_record.attempt_no,
                    items_json=ndr_record.items_json,
                    customer_name_masked=mask_name(customer.get("name")),
                    customer_phone_masked=mask_phone(customer.get("phone")),
                    customer_phone_hash=phone_hash,
                    shipment_city=str(address.get("city") or ""),
                    shipment_pincode=str(address.get("pincode") or ""),
                    preferred_language=pref_lang,
                    language=normalize_language_code(pref_lang, fallback="hinglish"),
                    state="opted_out",
                    outcome_action="opt_out_suppressed",
                    attempted_at=ndr_record.attempted_at,
                    created_at=now,
                    updated_at=now,
                )
                session.add(conv)
                session.flush()
                self._append_event(
                    session,
                    conv,
                    "conversation_suppressed_opted_out",
                    {"reason": "phone_hash_opted_out"},
                )
                session.commit()
                return TurnResult(
                    conversation_id=conv.id,
                    state=conv.state,
                    messages=[],
                    outcome_action="opt_out_suppressed",
                )

            conv = Conversation(
                tenant_key_hash=key_hash,
                awb=ndr_record.awb,
                ndr_id=ndr_record.ndr_id,
                brand=ndr_record.brand,
                reason_code=ndr_record.reason_code,
                courier_remark=ndr_record.courier_remark,
                cod_amount=ndr_record.cod_amount,
                attempt_no=ndr_record.attempt_no,
                items_json=ndr_record.items_json,
                customer_name_masked=mask_name(customer.get("name")),
                customer_phone_masked=mask_phone(customer.get("phone")),
                customer_phone_hash=phone_hash,
                shipment_city=str(address.get("city") or ""),
                shipment_pincode=str(address.get("pincode") or ""),
                preferred_language=pref_lang,
                language=normalize_language_code(pref_lang, fallback="hinglish"),
                state="opened",
                collected_data={},
                decision_trail=[],
                attempted_at=ndr_record.attempted_at,
                created_at=now,
                updated_at=now,
            )
            session.add(conv)
            session.flush()

            opening = templates.render_opening(
                preferred_language=pref_lang,
                reason_code=conv.reason_code,
                brand=conv.brand,
                awb=conv.awb,
                cod_amount=conv.cod_amount,
                tone=brand_cfg.tone,
            )
            saved_text = self._save_agent_reply(
                session,
                conv,
                opening,
                conv.language,
                metadata={"kind": "opening", "preferred_language": pref_lang},
            )
            self._append_event(
                session,
                conv,
                "conversation_opened",
                {
                    "conversation_id": conv.id,
                    "reason_code": conv.reason_code,
                    "preferred_language": pref_lang,
                },
            )
            session.commit()
            return TurnResult(
                conversation_id=conv.id,
                state=conv.state,
                messages=[{"text": saved_text}],
            )

    async def handle_customer_message(
        self,
        *,
        conversation_id: str,
        text: str,
        tms_api_key: str,
    ) -> TurnResult:
        """Process one customer message synchronously (serialized per conversation)."""
        lock = self._conv_locks[conversation_id]
        async with lock:
            return await self._handle_locked(conversation_id, text, tms_api_key)

    async def _handle_locked(
        self,
        conversation_id: str,
        text: str,
        tms_api_key: str,
    ) -> TurnResult:
        now = self._clock()

        # Load conversation snapshot & persist customer message
        with self._session_factory() as session:
            stmt = select(Conversation).where(Conversation.id == conversation_id)
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                stmt = stmt.with_for_update()
            conv = session.execute(stmt).scalar_one_or_none()
            if conv is None:
                raise KeyError(f"Conversation {conversation_id} not found")

            masked_in = mask_address_for_display(text)
            session.add(
                Message(
                    conversation_id=conv.id,
                    sender="customer",
                    text=text,
                    masked_text=masked_in,
                    created_at=now,
                )
            )
            conv.last_customer_message_at = now

            # Human takeover silences the automated agent completely
            if conv.taken_over_by:
                self._append_event(
                    session,
                    conv,
                    "customer_message_human_owned",
                    {"taken_over_by": conv.taken_over_by},
                )
                session.commit()
                return TurnResult(conversation_id=conv.id, state=conv.state, messages=[])

            # Already opted out or closed or resolved -> never trigger a second write!
            if conv.state == "opted_out":
                session.commit()
                return TurnResult(
                    conversation_id=conv.id,
                    state=conv.state,
                    messages=[],
                    outcome_action=conv.outcome_action,
                )

            if conv.state == "closed":
                session.commit()
                return TurnResult(
                    conversation_id=conv.id,
                    state=conv.state,
                    messages=[],
                    outcome_action=conv.outcome_action,
                )

            if conv.state == "resolved":
                session.commit()
                return TurnResult(
                    conversation_id=conv.id,
                    state=conv.state,
                    messages=[],
                    outcome_action=conv.outcome_action,
                )

            # Snapshot fields for async calls (pincode check / LLM / TMS write) outside DB lock
            snap = {
                "id": conv.id,
                "tenant_key_hash": conv.tenant_key_hash,
                "awb": conv.awb,
                "ndr_id": conv.ndr_id,
                "brand": conv.brand,
                "reason_code": conv.reason_code,
                "cod_amount": conv.cod_amount,
                "shipment_city": conv.shipment_city,
                "customer_phone_hash": conv.customer_phone_hash,
                "preferred_language": conv.preferred_language,
                "language": conv.language,
                "state": conv.state,
                "pending_action": conv.pending_action,
                "collected_data": dict(conv.collected_data or {}),
                "decision_trail": list(conv.decision_trail or []),
            }
            brand_cfg = get_brand_config(session, conv.brand)
            allowed_actions = list(brand_cfg.allowed_actions or [])
            session.commit()

        # === PRIORITY 1: Pre-LLM Deterministic STOP / Opt-Out ===
        if is_opt_out_message(text):
            lang = detect_script_language(text, fallback=snap["language"])
            return await self._execute_opt_out(snap, lang, text, tms_api_key)

        # === PRIORITY 2: Pre-LLM Explicit Confirmation (when awaiting_confirmation) ===
        if snap["state"] == "awaiting_confirmation":
            if _EXPLICIT_YES_RE.match(text):
                lang = detect_script_language(text, fallback=snap["language"])
                return await self._execute_confirmed_write(snap, lang, text, tms_api_key)
            if _EXPLICIT_NO_RE.match(text):
                lang = detect_script_language(text, fallback=snap["language"])
                return self._transition_and_reply(
                    conversation_id=snap["id"],
                    new_state="collecting",
                    lang=lang,
                    reply_text=templates.render_change_prompt(lang),
                    trail_entry={
                        "at": self._clock().isoformat(),
                        "customer_masked": mask_address_for_display(text),
                        "intent": "confirm_no",
                        "validations": ["confirmation_declined"],
                    },
                )

        # === PRIORITY 3: Pre-LLM Code-Only Address & Pincode Parser (NEVER sent to LLM!) ===
        in_addr_flow = (
            snap["pending_action"] == "address_update" and snap["state"] in ("collecting", "awaiting_confirmation")
        )
        awaiting_field = snap["collected_data"].get("awaiting_field")
        if contains_address_or_pincode(text, in_address_collection=in_addr_flow, awaiting_field=awaiting_field):
            lang = detect_script_language(text, fallback=snap["language"])
            return await self._handle_address_in_code(snap, lang, text, tms_api_key, allowed_actions)

        # === PRIORITY 4: Strict-JSON LLM Intent & Slot Extraction (Zero PII) ===
        ext, llm_meta = await self.llm_client.extract(
            customer_text=text,
            state=snap["state"],
            reason_code=snap["reason_code"],
            pending_action=snap["pending_action"],
            conversation_id=snap["id"],
            fallback_lang=snap["language"],
        )
        lang = normalize_language_code(ext.language, fallback=snap["language"])
        trail_base = {
            "at": self._clock().isoformat(),
            "customer_masked": mask_address_for_display(text),
            "intent": ext.intent,
            "day_word": ext.day_word,
            "slot": ext.slot,
            "language": lang,
            "llm_fallback": llm_meta.fallback_used,
        }

        # Confirmation via LLM when phrased unusually (e.g. "sounds good, go ahead")
        if snap["state"] == "awaiting_confirmation" and ext.intent == "confirm_yes":
            return await self._execute_confirmed_write(snap, lang, text, tms_api_key, trail_extra=trail_base)

        if snap["state"] == "awaiting_confirmation" and ext.intent in ("confirm_no", "change_request"):
            return self._transition_and_reply(
                conversation_id=snap["id"],
                new_state="collecting",
                lang=lang,
                reply_text=templates.render_change_prompt(lang),
                trail_entry={**trail_base, "validations": ["confirmation_declined"]},
            )

        # Abuse -> polite close, desk contact, NO write
        if ext.intent == "abuse":
            return self._transition_and_reply(
                conversation_id=snap["id"],
                new_state="closed",
                lang=lang,
                outcome_action="close_politely",
                reply_text=templates.render_close_politely(lang, self.desk_contact),
                trail_entry={**trail_base, "validations": ["abuse_detected_no_write"]},
            )

        # Discount / refund / free delivery demand -> promise nothing, NO write
        if ext.intent == "discount_or_refund":
            return self._transition_and_reply(
                conversation_id=snap["id"],
                new_state="collecting",
                lang=lang,
                outcome_action="no_promise",
                reply_text=templates.render_no_promise(lang),
                trail_entry={**trail_base, "validations": ["no_promise_policy"]},
            )

        # Off-topic -> steer back, NO write
        if ext.intent == "off_topic":
            return self._transition_and_reply(
                conversation_id=snap["id"],
                new_state="collecting" if snap["state"] == "opened" else snap["state"],
                lang=lang,
                outcome_action="redirect",
                reply_text=templates.render_redirect(lang, snap["awb"]),
                trail_entry={**trail_base, "validations": ["off_topic_redirect"]},
            )

        # Human handoff requested -> hand off to desk, NO write
        if ext.intent == "human_handoff":
            return self._transition_and_reply(
                conversation_id=snap["id"],
                new_state="handed_off",
                lang=lang,
                handoff_reason="customer_requested_human",
                reply_text=templates.render_handoff_to_human(lang, self.desk_contact),
                trail_entry={**trail_base, "validations": ["human_handoff"]},
            )

        # Re-attempt flow (also catches follow-up providing just a date or just a slot!)
        if ext.intent == "reattempt" or (
            snap["pending_action"] == "reattempt" and (ext.day_word or ext.slot)
        ):
            if "reattempt" not in allowed_actions:
                return self._transition_and_reply(
                    conversation_id=snap["id"],
                    new_state="collecting",
                    lang=lang,
                    reply_text=templates.render_action_not_allowed(lang, "reattempt"),
                    trail_entry={**trail_base, "validations": ["blocked_by_brand_config"]},
                )
            return self._handle_reattempt_collect(snap, lang, ext.day_word, ext.slot, trail_base)

        # Address intent without address details yet -> ask for house no, landmark, pincode
        if ext.intent == "address_update":
            if "address_update" not in allowed_actions:
                return self._transition_and_reply(
                    conversation_id=snap["id"],
                    new_state="collecting",
                    lang=lang,
                    reply_text=templates.render_action_not_allowed(lang, "address_update"),
                    trail_entry={**trail_base, "validations": ["blocked_by_brand_config"]},
                )
            collected = dict(snap["collected_data"])
            collected["awaiting_field"] = "line1"
            return self._transition_and_reply(
                conversation_id=snap["id"],
                new_state="collecting",
                pending_action="address_update",
                collected_data=collected,
                lang=lang,
                reply_text=templates.render_ask_address_field(lang, "line1"),
                trail_entry={**trail_base, "validations": ["awaiting_address_fields"]},
            )

        # Prepaid switch -> confirm before writing
        if ext.intent == "prepaid":
            if "prepaid" not in allowed_actions:
                return self._transition_and_reply(
                    conversation_id=snap["id"],
                    new_state="collecting",
                    lang=lang,
                    reply_text=templates.render_action_not_allowed(lang, "prepaid"),
                    trail_entry={**trail_base, "validations": ["blocked_by_brand_config"]},
                )
            return self._transition_and_reply(
                conversation_id=snap["id"],
                new_state="awaiting_confirmation",
                pending_action="prepaid",
                collected_data={"mode": "prepaid"},
                lang=lang,
                reply_text=templates.render_confirm_prepaid(lang, snap["awb"], snap["cod_amount"]),
                trail_entry={**trail_base, "validations": ["prepaid_awaiting_confirmation"]},
            )

        # Refusal / "not ordered" -> do not argue, confirm then RTO
        if ext.intent == "rto":
            if "rto" not in allowed_actions:
                return self._transition_and_reply(
                    conversation_id=snap["id"],
                    new_state="collecting",
                    lang=lang,
                    reply_text=templates.render_action_not_allowed(lang, "rto"),
                    trail_entry={**trail_base, "validations": ["blocked_by_brand_config"]},
                )
            reason = "NOT_ORDERED" if ext.rto_reason == "not_ordered" else "CUSTOMER_REFUSED"
            return self._transition_and_reply(
                conversation_id=snap["id"],
                new_state="awaiting_confirmation",
                pending_action="rto",
                collected_data={"reason": reason},
                lang=lang,
                reply_text=templates.render_confirm_rto(lang, snap["awb"]),
                trail_entry={**trail_base, "validations": [f"rto_reason={reason}", "awaiting_confirmation"]},
            )

        # Unclear fallback
        return self._transition_and_reply(
            conversation_id=snap["id"],
            new_state="collecting" if snap["state"] == "opened" else snap["state"],
            lang=lang,
            reply_text=templates.render_redirect(lang, snap["awb"]),
            trail_entry={**trail_base, "validations": ["unclear_steered_back"]},
        )

    def _handle_reattempt_collect(
        self,
        snap: dict[str, Any],
        lang: str,
        day_word: Optional[str],
        slot: Optional[str],
        trail_base: dict[str, Any],
    ) -> TurnResult:
        collected = dict(snap["collected_data"]) if snap["pending_action"] == "reattempt" else {}
        validations: list[str] = []

        # Later correction replaces old value; preserve other field!
        if slot in ("morning", "afternoon", "evening"):
            collected["slot"] = slot
            validations.append(f"slot={slot}")

        if day_word:
            res = resolve_reattempt_date(day_word, now_utc=self._clock())
            if not res.valid:
                # Reject Sunday or out-of-range, clear stale date, keep valid slot!
                collected.pop("date", None)
                collected.pop("weekday", None)
                validations.append(f"date_rejected:{res.error_code}:{res.date_iso or day_word}")
                return self._transition_and_reply(
                    conversation_id=snap["id"],
                    new_state="collecting",
                    pending_action="reattempt",
                    collected_data=collected,
                    lang=lang,
                    reply_text=templates.render_reattempt_invalid_date(
                        lang, res.error_code or "out_of_range", self._valid_dates_summary(lang)
                    ),
                    trail_entry={**trail_base, "validations": validations},
                )
            collected["date"] = res.date_iso
            collected["weekday"] = res.weekday_en
            validations.append(f"date_valid:{res.date_iso}:{res.weekday_en}")

        has_date = bool(collected.get("date"))
        has_slot = bool(collected.get("slot"))

        if not has_date or not has_slot:
            validations.append(f"missing:date={not has_date},slot={not has_slot}")
            return self._transition_and_reply(
                conversation_id=snap["id"],
                new_state="collecting",
                pending_action="reattempt",
                collected_data=collected,
                lang=lang,
                reply_text=templates.render_ask_reattempt_missing(
                    lang,
                    missing_date=not has_date,
                    missing_slot=not has_slot,
                    valid_dates_str=self._valid_dates_summary(lang),
                ),
                trail_entry={**trail_base, "validations": validations},
            )

        validations.append("reattempt_ready_for_confirmation")
        return self._transition_and_reply(
            conversation_id=snap["id"],
            new_state="awaiting_confirmation",
            pending_action="reattempt",
            collected_data=collected,
            lang=lang,
            reply_text=templates.render_confirm_reattempt(
                lang, collected["date"], collected["slot"], snap["awb"]
            ),
            trail_entry={**trail_base, "validations": validations},
        )

    async def _handle_address_in_code(
        self,
        snap: dict[str, Any],
        lang: str,
        text: str,
        tms_api_key: str,
        allowed_actions: list[str],
    ) -> TurnResult:
        """100% code-only address parsing + 6-digit & TMS pincode serviceability validation."""
        if "address_update" not in allowed_actions:
            return self._transition_and_reply(
                conversation_id=snap["id"],
                new_state="collecting",
                lang=lang,
                reply_text=templates.render_action_not_allowed(lang, "address_update"),
                trail_entry={
                    "at": self._clock().isoformat(),
                    "customer_masked": mask_address_for_display(text),
                    "intent": "address_update",
                    "parsed_in_code": True,
                    "validations": ["blocked_by_brand_config"],
                },
            )

        collected = dict(snap["collected_data"]) if snap["pending_action"] == "address_update" else {}
        awaiting_field = collected.get("awaiting_field")
        parsed = parse_address_in_code(text, existing=collected, awaiting_field=awaiting_field)
        validations: list[str] = ["parsed_in_code_no_llm"]

        # Update any newly supplied fields (later correction replaces old value, other fields preserved)
        if parsed.line1:
            collected["line1"] = parsed.line1
            validations.append("line1_captured")
        if parsed.landmark:
            collected["landmark"] = parsed.landmark
            validations.append("landmark_captured")

        # Stage 1: Malformed pincode (not 6 digits) -> reject pincode, keep other fields!
        if parsed.invalid_pincode:
            collected.pop("pincode", None)
            collected.pop("pincode_verified", None)
            collected["awaiting_field"] = "pincode"
            validations.append(f"pincode_rejected_format:{parsed.invalid_pincode}")
            return self._transition_and_reply(
                conversation_id=snap["id"],
                new_state="collecting",
                pending_action="address_update",
                collected_data=collected,
                lang=lang,
                reply_text=templates.render_bad_pincode(lang, parsed.invalid_pincode, unserved=False),
                trail_entry={
                    "at": self._clock().isoformat(),
                    "customer_masked": mask_address_for_display(text),
                    "intent": "address_update",
                    "parsed_in_code": True,
                    "validations": validations,
                },
            )

        # Stage 2: 6-digit pincode -> verify via GET /v1/pincodes/{pincode} BEFORE confirming/writing!
        if parsed.pincode:
            pin_resp = await self.tms_client.check_pincode(tms_api_key, parsed.pincode, priority="write")
            if not (pin_resp.get("valid") and pin_resp.get("serviceable")):
                collected.pop("pincode", None)
                collected.pop("pincode_verified", None)
                collected["awaiting_field"] = "pincode"
                validations.append(f"pincode_rejected_unserved:{parsed.pincode}")
                return self._transition_and_reply(
                    conversation_id=snap["id"],
                    new_state="collecting",
                    pending_action="address_update",
                    collected_data=collected,
                    lang=lang,
                    reply_text=templates.render_bad_pincode(lang, parsed.pincode, unserved=True),
                    trail_entry={
                        "at": self._clock().isoformat(),
                        "customer_masked": mask_address_for_display(text),
                        "intent": "address_update",
                        "parsed_in_code": True,
                        "validations": validations,
                    },
                )
            collected["pincode"] = parsed.pincode
            collected["pincode_verified"] = True
            validations.append(f"pincode_serviceable:{parsed.pincode}")

        # Check remaining required fields: line1, landmark, pincode
        for req_field in ("line1", "landmark", "pincode"):
            if not collected.get(req_field):
                collected["awaiting_field"] = req_field
                validations.append(f"missing:{req_field}")
                return self._transition_and_reply(
                    conversation_id=snap["id"],
                    new_state="collecting",
                    pending_action="address_update",
                    collected_data=collected,
                    lang=lang,
                    reply_text=templates.render_ask_address_field(lang, req_field),
                    trail_entry={
                        "at": self._clock().isoformat(),
                        "customer_masked": mask_address_for_display(text),
                        "intent": "address_update",
                        "parsed_in_code": True,
                        "validations": validations,
                    },
                )

        # All 3 fields present + pincode verified! Move to awaiting_confirmation
        collected.pop("awaiting_field", None)
        collected["city"] = collected.get("city") or snap["shipment_city"]
        validations.append("address_ready_for_confirmation")
        return self._transition_and_reply(
            conversation_id=snap["id"],
            new_state="awaiting_confirmation",
            pending_action="address_update",
            collected_data=collected,
            lang=lang,
            reply_text=templates.render_confirm_address(
                lang,
                collected["line1"],
                collected["landmark"],
                collected["city"],
                collected["pincode"],
                snap["awb"],
            ),
            masked_text_override=f"[Address confirmation prompt for {snap['awb']}: street masked, pincode ***{collected['pincode'][-3:]}]",
            trail_entry={
                "at": self._clock().isoformat(),
                "customer_masked": mask_address_for_display(text),
                "intent": "address_update",
                "parsed_in_code": True,
                "validations": validations,
            },
        )

    async def _execute_opt_out(
        self,
        snap: dict[str, Any],
        lang: str,
        raw_text: str,
        tms_api_key: str,
    ) -> TurnResult:
        # Transition -> writing
        with self._session_factory() as session:
            conv = session.get(Conversation, snap["id"])
            assert conv is not None
            conv.state = "writing"
            conv.language = lang
            conv.pending_action = "opt_out"
            session.commit()

        write_res = await self.tms_client.write_opt_out(
            tms_api_key, awb=snap["awb"], ndr_id=snap["ndr_id"]
        )

        with self._session_factory() as session:
            conv = session.get(Conversation, snap["id"])
            assert conv is not None
            now = self._clock()
            # Always suppress phone_hash locally even if TMS had an error, so we NEVER spam them again!
            self._add_opt_out_phone(session, conv.tenant_key_hash, conv.customer_phone_hash, conv.awb)

            trail = list(conv.decision_trail or [])
            trail.append(
                {
                    "at": now.isoformat(),
                    "customer_masked": mask_address_for_display(raw_text),
                    "intent": "opt_out",
                    "matched_pre_llm": True,
                    "idempotency_key": write_res.idempotency_key,
                    "attempts": write_res.attempts,
                    "write_ok": write_res.ok,
                    "response_status": write_res.status_code,
                }
            )
            conv.decision_trail = trail
            conv.outbox_id = write_res.outbox_id

            if write_res.ok:
                conv.state = "opted_out"
                conv.outcome_action = "opt_out"
                conv.resolved_at = now
                reply = self._save_agent_reply(
                    session, conv, templates.render_opt_out_confirmed(lang), lang, {"kind": "opt_out_done"}
                )
            else:
                conv.state = "handed_off"
                conv.handoff_reason = f"opt_out_write_failed:{write_res.error}"
                reply = self._save_agent_reply(
                    session,
                    conv,
                    templates.render_write_failed(lang, conv.awb, self.desk_contact),
                    lang,
                    {"kind": "write_failed"},
                )
            self._append_event(
                session,
                conv,
                "opt_out_processed",
                {"ok": write_res.ok, "idempotency_key": write_res.idempotency_key},
            )
            session.commit()
            return TurnResult(
                conversation_id=conv.id,
                state=conv.state,
                messages=[{"text": reply}],
                outcome_action=conv.outcome_action,
                write_result=write_res,
            )

    async def _execute_confirmed_write(
        self,
        snap: dict[str, Any],
        lang: str,
        raw_text: str,
        tms_api_key: str,
        trail_extra: Optional[dict[str, Any]] = None,
    ) -> TurnResult:
        action = snap["pending_action"]
        collected = dict(snap["collected_data"] or {})
        if not action:
            return self._transition_and_reply(
                conversation_id=snap["id"],
                new_state="collecting",
                lang=lang,
                reply_text=templates.render_redirect(lang, snap["awb"]),
            )

        # Persist state = writing BEFORE network call
        with self._session_factory() as session:
            conv = session.get(Conversation, snap["id"])
            assert conv is not None
            conv.state = "writing"
            conv.language = lang
            session.commit()

        # Execute exact TMS write synchronously
        if action == "reattempt":
            write_res = await self.tms_client.write_reattempt(
                tms_api_key,
                awb=snap["awb"],
                ndr_id=snap["ndr_id"],
                date_str=collected["date"],
                slot=collected["slot"],
                note="Confirmed by customer via chat",
            )
            success_msg = templates.render_reattempt_done(
                lang, collected["date"], collected["slot"], snap["awb"]
            )
        elif action == "address_update":
            # Address update ONLY — never also book a re-attempt (per PROMPT.md)
            write_res = await self.tms_client.write_address(
                tms_api_key,
                awb=snap["awb"],
                ndr_id=snap["ndr_id"],
                line1=collected["line1"],
                landmark=collected["landmark"],
                city=collected.get("city") or snap["shipment_city"],
                pincode=collected["pincode"],
            )
            success_msg = templates.render_address_done(lang, snap["awb"], collected["pincode"])
        elif action == "prepaid":
            write_res = await self.tms_client.write_payment_mode(
                tms_api_key,
                awb=snap["awb"],
                ndr_id=snap["ndr_id"],
                mode="prepaid",
            )
            link = (write_res.response_body or {}).get("payment_link")
            success_msg = templates.render_prepaid_done(lang, snap["awb"], link)
        elif action == "rto":
            write_res = await self.tms_client.write_rto(
                tms_api_key,
                awb=snap["awb"],
                ndr_id=snap["ndr_id"],
                reason=collected.get("reason", "CUSTOMER_REFUSED"),
            )
            success_msg = templates.render_rto_done(lang, snap["awb"])
        else:
            raise ValueError(f"Unsupported pending action: {action}")

        with self._session_factory() as session:
            conv = session.get(Conversation, snap["id"])
            assert conv is not None
            now = self._clock()
            trail = list(conv.decision_trail or [])
            trail.append(
                {
                    **(trail_extra or {}),
                    "at": now.isoformat(),
                    "customer_masked": mask_address_for_display(raw_text),
                    "confirmation": "explicit_yes",
                    "action": action,
                    "idempotency_key": write_res.idempotency_key,
                    "attempts": write_res.attempts,
                    "verified_via_timeline": write_res.verified_via_timeline,
                    "write_ok": write_res.ok,
                    "response_status": write_res.status_code,
                    "error": write_res.error,
                }
            )
            conv.decision_trail = trail
            conv.outbox_id = write_res.outbox_id

            if write_res.ok:
                conv.state = "resolved"
                conv.outcome_action = action
                conv.resolved_at = now
                reply = self._save_agent_reply(
                    session,
                    conv,
                    success_msg,
                    lang,
                    {"kind": f"{action}_done", "outbox_id": write_res.outbox_id},
                )
            else:
                # NEVER say "done" if a write failed!
                conv.state = "handed_off"
                conv.handoff_reason = f"tms_write_failed:{action}:{write_res.error}"
                reply = self._save_agent_reply(
                    session,
                    conv,
                    templates.render_write_failed(lang, conv.awb, self.desk_contact),
                    lang,
                    {"kind": "write_failed", "error": write_res.error},
                )
            self._append_event(
                session,
                conv,
                f"outcome_{action}_{'resolved' if write_res.ok else 'failed'}",
                {
                    "ok": write_res.ok,
                    "idempotency_key": write_res.idempotency_key,
                    "attempts": write_res.attempts,
                    "verified_via_timeline": write_res.verified_via_timeline,
                },
            )
            session.commit()
            return TurnResult(
                conversation_id=conv.id,
                state=conv.state,
                messages=[{"text": reply}],
                outcome_action=conv.outcome_action,
                write_result=write_res,
            )

    def _transition_and_reply(
        self,
        *,
        conversation_id: str,
        new_state: str,
        lang: str,
        reply_text: str,
        pending_action: Optional[str] = None,
        collected_data: Optional[dict[str, Any]] = None,
        outcome_action: Optional[str] = None,
        handoff_reason: Optional[str] = None,
        trail_entry: Optional[dict[str, Any]] = None,
        masked_text_override: Optional[str] = None,
    ) -> TurnResult:
        with self._session_factory() as session:
            conv = session.get(Conversation, conversation_id)
            assert conv is not None
            conv.state = new_state
            conv.language = lang
            if pending_action is not None:
                conv.pending_action = pending_action
            if collected_data is not None:
                conv.collected_data = collected_data
            if outcome_action is not None:
                conv.outcome_action = outcome_action
            if handoff_reason is not None:
                conv.handoff_reason = handoff_reason
            if trail_entry is not None:
                trail = list(conv.decision_trail or [])
                trail.append(trail_entry)
                conv.decision_trail = trail
            saved = self._save_agent_reply(
                session, conv, reply_text, lang, masked_text_override=masked_text_override
            )
            self._append_event(
                session,
                conv,
                f"state_{new_state}",
                {"pending_action": conv.pending_action, "outcome_action": conv.outcome_action},
            )
            session.commit()
            return TurnResult(
                conversation_id=conv.id,
                state=conv.state,
                messages=[{"text": saved}],
                outcome_action=conv.outcome_action,
            )

    def process_due_reminders(self, reminder_delay_minutes: int = 30) -> dict[str, int]:
        """No-reply lifecycle: after `reminder_delay_minutes`, send 1 reminder; after another delay, hand off."""
        now = self._clock()
        cutoff = now - dt.timedelta(minutes=reminder_delay_minutes)
        reminded = 0
        handed_off = 0

        with self._session_factory() as session:
            convs = (
                session.execute(
                    select(Conversation).where(
                        Conversation.state.in_(("opened", "collecting", "awaiting_confirmation")),
                        Conversation.taken_over_by.is_(None),
                    )
                )
                .scalars()
                .all()
            )
            for conv in convs:
                timestamps = []
                for ts in (conv.last_customer_message_at, conv.last_agent_message_at, conv.created_at):
                    if ts is not None:
                        timestamps.append(
                            ts.replace(tzinfo=dt.timezone.utc) if ts.tzinfo is None else ts.astimezone(dt.timezone.utc)
                        )
                last_activity = max(timestamps) if timestamps else now
                if last_activity > cutoff:
                    continue

                if conv.reminder_sent_at is None:
                    msg = templates.render_reminder(
                        conv.language,
                        conv.brand,
                        conv.awb,
                        preferred_language=conv.preferred_language,
                    )
                    self._save_agent_reply(session, conv, msg, conv.language, {"kind": "reminder"})
                    conv.reminder_sent_at = now
                    self._append_event(session, conv, "reminder_sent", {"after_minutes": reminder_delay_minutes})
                    reminded += 1
                else:
                    rem_at = conv.reminder_sent_at
                    if rem_at.tzinfo is None:
                        rem_at = rem_at.replace(tzinfo=dt.timezone.utc)
                    if rem_at <= cutoff:
                        conv.state = "handed_off"
                        conv.outcome_action = "no_reply"
                        conv.handoff_reason = "no_reply_after_reminder"
                        self._append_event(
                            session, conv, "handed_off_no_reply", {"reminder_sent_at": rem_at.isoformat()}
                        )
                        handed_off += 1
            session.commit()

        return {"reminded": reminded, "handed_off": handed_off}
