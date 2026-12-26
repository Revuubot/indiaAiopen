from __future__ import annotations

import datetime as dt
from typing import Any, Callable, Optional

from app.agent.dates import valid_reattempt_dates
from app.db.models import Conversation, TmsOutbox


def _mask_tms_response(action: str, body: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(body, dict):
        return {}
    out = dict(body)
    if "address" in out and isinstance(out["address"], dict):
        addr = dict(out["address"])
        if addr.get("line1"):
            raw = str(addr["line1"])
            addr["line1"] = (raw[:6] + " *** [masked]") if len(raw) > 6 else "[masked]"
        if addr.get("pincode"):
            pin = str(addr["pincode"])
            addr["pincode"] = f"***{pin[-3:]}" if len(pin) >= 3 else "***"
        out["address"] = addr
    if "timeline" in out and isinstance(out["timeline"], list):
        masked_tl = []
        for ev in out["timeline"]:
            if isinstance(ev, dict) and ev.get("event") == "ADDRESS_UPDATED":
                masked_tl.append({**ev, "detail": "[Updated address masked]"})
            else:
                masked_tl.append(ev)
        out["timeline"] = masked_tl
    return out


def build_decision_trail(conv: Conversation, outbox_rows: list[TmsOutbox]) -> list[dict[str, Any]]:
    """Build 'Why this write?' decision trail entries for every TMS write on a conversation.

    All PII (phones and street addresses) remain strictly masked.
    """
    trail_steps = list(conv.decision_trail or [])
    results: list[dict[str, Any]] = []

    # Collect pre-write intent & validation steps
    pre_steps = [t for t in trail_steps if not t.get("idempotency_key")]
    all_validations: list[str] = []
    customer_messages_masked: list[str] = []
    extracted_intents: list[dict[str, Any]] = []

    for st in pre_steps:
        if st.get("customer_masked"):
            customer_messages_masked.append(str(st["customer_masked"]))
        for v in st.get("validations") or []:
            all_validations.append(str(v))
        extracted_intents.append(
            {
                "intent": st.get("intent"),
                "day_word": st.get("day_word"),
                "slot": st.get("slot"),
                "language": st.get("language") or conv.language,
                "parsed_in_code": bool(st.get("parsed_in_code", False)),
            }
        )

    for ob in outbox_rows:
        matching_write_step = next(
            (t for t in trail_steps if t.get("idempotency_key") == ob.idempotency_key),
            {},
        )
        if ob.action == "opt_out":
            c_msgs = [str(matching_write_step.get("customer_masked") or "STOP")]
            intent_summary = {"intent": "opt_out", "matched_pre_llm": True, "language": conv.language}
            validations = ["pre_llm_stop_match", "phone_hash_suppressed_tenant_wide"]
            confirmation = "immediate_opt_out_no_confirmation_required"
        else:
            c_msgs = list(customer_messages_masked)
            if matching_write_step.get("customer_masked"):
                c_msgs.append(str(matching_write_step["customer_masked"]))
            intent_summary = extracted_intents[-1] if extracted_intents else {"intent": ob.action, "language": conv.language}
            validations = list(all_validations)
            confirmation = str(matching_write_step.get("confirmation") or "explicit_yes")

        results.append(
            {
                "outbox_id": ob.id,
                "action": ob.action,
                "status": ob.status,
                "customer_messages_masked": c_msgs,
                "extracted_intent": intent_summary,
                "validations": validations,
                "confirmation": confirmation,
                "idempotency_key": ob.idempotency_key,
                "attempts": ob.attempts,
                "attempt_log": list(ob.attempt_log or []),
                "tms_response": {
                    "status_code": ob.response_status,
                    "verified_via_timeline": ob.verified_via_timeline,
                    "body": _mask_tms_response(ob.action, ob.response_body),
                    "last_error": ob.last_error,
                },
                "created_at": ob.created_at.isoformat() if ob.created_at else None,
            }
        )
    return results


def build_quick_replies(
    conv: Conversation,
    clock: Optional[Callable[[], dt.datetime]] = None,
) -> list[dict[str, str]]:
    """Bonus #3: Contextual quick-reply chips (valid IST dates excluding Sunday, slots, Yes, Change, Talk to a person).

    Only used by Customer Chat UI (/api/chat/*); never emitted on /api/eval/*.
    """
    if conv.taken_over_by or conv.state in ("resolved", "closed", "opted_out", "handed_off", "writing"):
        return []

    if conv.state == "awaiting_confirmation":
        return [
            {"label": "Yes", "value": "Yes, correct", "kind": "confirm"},
            {"label": "Change", "value": "Change", "kind": "change"},
            {"label": "Talk to a person", "value": "Talk to a person", "kind": "handoff"},
        ]

    now = clock() if clock else dt.datetime.now(dt.timezone.utc)
    collected = dict(conv.collected_data or {})
    chips: list[dict[str, str]] = []

    if conv.pending_action != "address_update":
        if not collected.get("date"):
            for d in valid_reattempt_dates(now):
                chips.append(
                    {
                        "label": f"{d['weekday_en'][:3]} {d['date']}",
                        "value": f"Deliver on {d['date']}",
                        "kind": "date",
                    }
                )
        if not collected.get("slot"):
            for slot_val, slot_label in (
                ("morning", "Morning"),
                ("afternoon", "Afternoon"),
                ("evening", "Evening"),
            ):
                chips.append({"label": slot_label, "value": slot_val, "kind": "slot"})

    if conv.state == "collecting":
        chips.append({"label": "Change", "value": "Change", "kind": "change"})
    chips.append({"label": "Talk to a person", "value": "Talk to a person", "kind": "handoff"})
    return chips


def build_handoff_card(conv: Conversation, outbox_rows: list[TmsOutbox]) -> dict[str, Any]:
    """Bonus #4: Desk handoff card built purely from stored state (ZERO LLM calls, PII masked)."""
    raw_collected = dict(conv.collected_data or {})
    collected: dict[str, Any] = {}
    missing: list[str] = []

    if conv.pending_action == "address_update" or conv.reason_code == "ADDRESS_ISSUE":
        if raw_collected.get("line1"):
            collected["line1"] = "Captured (masked)"
        else:
            missing.append("house_number_and_street")
        if raw_collected.get("landmark"):
            collected["landmark"] = str(raw_collected["landmark"])
        else:
            missing.append("landmark")
        if raw_collected.get("pincode") and raw_collected.get("pincode_verified"):
            pin = str(raw_collected["pincode"])
            collected["pincode"] = f"***{pin[-3:]} (serviceable)"
        else:
            missing.append("valid_serviceable_6_digit_pincode")
        if conv.state == "awaiting_confirmation":
            missing.append("customer_confirmation")
    elif conv.pending_action == "reattempt" or conv.reason_code in (
        "CUSTOMER_NOT_REACHABLE",
        "FUTURE_DELIVERY_REQUESTED",
    ):
        if raw_collected.get("date"):
            collected["date"] = raw_collected["date"]
            if raw_collected.get("weekday"):
                collected["weekday"] = raw_collected["weekday"]
        else:
            missing.append("reattempt_date")
        if raw_collected.get("slot"):
            collected["slot"] = raw_collected["slot"]
        else:
            missing.append("time_slot")
        if conv.state == "awaiting_confirmation":
            missing.append("customer_confirmation")
    elif conv.pending_action == "prepaid":
        collected["intent"] = "prepaid"
        if conv.state != "resolved":
            missing.append("customer_confirmation")
    elif conv.pending_action == "rto":
        collected["intent"] = "rto"
        collected["rto_reason"] = raw_collected.get("reason", "CUSTOMER_REFUSED")
        if conv.state != "resolved":
            missing.append("customer_confirmation")
    else:
        if conv.last_customer_message_at is None:
            missing.append("customer_response")
        else:
            missing.append("clear_delivery_outcome")

    if conv.state == "resolved":
        missing = []

    # Determine why handed off
    hr = conv.handoff_reason or ""
    failed_outbox = [ob for ob in outbox_rows if ob.status == "failed"]
    if hr == "no_reply_after_reminder":
        why = "Customer did not reply after opening message and 1 follow-up reminder."
        if "customer_response" not in missing:
            missing = ["customer_response"]
    elif hr == "customer_requested_human":
        why = "Customer explicitly requested to speak with a human desk agent."
    elif hr.startswith("tms_write_failed") or hr.startswith("opt_out_write_failed") or failed_outbox:
        last_err = failed_outbox[-1].last_error if failed_outbox else hr
        why = f"TMS write failed after bounded retries ({last_err})."
    elif conv.taken_over_by:
        why = f"Ops desk agent '{conv.taken_over_by}' manually took over the conversation."
    elif conv.state == "closed":
        why = "Conversation closed politely due to abusive customer message; no TMS write executed."
    elif conv.state == "opted_out":
        why = "Customer opted out (STOP); do not message or call."
    else:
        why = f"Conversation currently in '{conv.state}' state."

    # Deterministic suggested next step for Fatima's NDR desk
    lang_label = {"en": "English", "hi": "Hindi", "hinglish": "Hinglish", "ta": "Tamil"}.get(conv.language, conv.language)
    if conv.state == "opted_out":
        next_step = "Do NOT contact customer; phone hash is suppressed. Follow standard RTO policy if shipment remains undelivered."
    elif hr.startswith("tms_write_failed") or failed_outbox:
        next_step = f"Verify shipment {conv.awb} in TMS portal and manually apply the confirmed '{conv.pending_action or 'outcome'}' update."
    elif hr == "no_reply_after_reminder":
        next_step = f"Place one outbound desk call in {lang_label} to confirm re-attempt slot, address fix, prepaid link, or RTO before cutoff."
    elif conv.pending_action == "address_update" and missing:
        next_step = f"Call customer in {lang_label} to collect missing {', '.join(missing)} (keep already-collected fields), verify pincode, and update TMS."
    elif conv.pending_action == "reattempt" and missing:
        next_step = f"Call customer in {lang_label} to confirm missing {', '.join(missing)} (non-Sunday, within 3 days IST) and schedule re-attempt."
    elif conv.state == "closed":
        next_step = "Wait for customer to reach out via desk helpline; do not re-initiate outbound chat."
    elif conv.state == "resolved":
        next_step = f"No desk action required — outcome '{conv.outcome_action}' already written to TMS."
    else:
        next_step = f"Contact customer in {lang_label} to capture and confirm their preferred delivery outcome."

    return {
        "awb": conv.awb,
        "ndr_id": conv.ndr_id,
        "brand": conv.brand,
        "language": conv.language,
        "state": conv.state,
        "reason": conv.reason_code,
        "courier_remark": conv.courier_remark,
        "collected": collected,
        "missing": missing,
        "why_handed_off": why,
        "suggested_next_step": next_step,
        "built_from_stored_state": True,
        "llm_called": False,
    }


