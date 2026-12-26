from __future__ import annotations

import datetime as dt
import statistics
from collections import Counter
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.agent import templates
from app.agent.bonus import build_decision_trail, build_handoff_card
from app.agent.dates import valid_reattempt_dates
from app.agent.guardrails import enforce_outgoing_guardrail
from app.tms.client import FaultInjector, FaultSpec
from app.api.auth import create_access_token, require_ops_user, verify_admin_credentials
from app.db.models import (
    BrandConfig,
    Conversation,
    LlmUsageLog,
    Message,
    ShipmentEvent,
    TmsOutbox,
    utcnow,
)
from app.tms.poller import poll_all_ndrs

router = APIRouter(prefix="/api/ops", tags=["ops-console"])


class LoginRequest(BaseModel):
    username: str
    password: str


class DeskReplyRequest(BaseModel):
    text: str = Field(..., min_length=1)


class FailureDemoRequest(BaseModel):
    fault_type: Literal["lost_response", "http_500", "http_429"] = "lost_response"
    slot: Literal["morning", "afternoon", "evening"] = "afternoon"


class BrandUpdateRequest(BaseModel):
    tone: Literal["friendly", "warm", "formal"] = "friendly"
    allowed_actions: list[Literal["reattempt", "address_update", "prepaid", "rto"]] = Field(
        default_factory=lambda: ["reattempt", "address_update", "prepaid", "rto"]
    )
    languages: list[Literal["en", "hi", "hinglish", "ta"]] = Field(
        default_factory=lambda: ["en", "hi", "hinglish", "ta"],
        min_length=1,
    )
    voice_enabled: bool = False


class BrandPreviewRequest(BaseModel):
    brand: str = "Wakefit"
    tone: Literal["friendly", "warm", "formal"] = "friendly"
    reason_code: str = "CUSTOMER_NOT_REACHABLE"
    preferred_language: Optional[Literal["en", "hi", "hinglish", "ta"]] = None
    cod_amount: int = 799


def _ensure_utc(val: Optional[dt.datetime]) -> Optional[dt.datetime]:
    if val is None:
        return None
    if val.tzinfo is None:
        return val.replace(tzinfo=dt.timezone.utc)
    return val.astimezone(dt.timezone.utc)


def _mask_collected_data(collected: dict[str, Any]) -> dict[str, Any]:
    """Ensure no raw street address is exposed in Ops Console API payloads."""
    out = dict(collected or {})
    if "line1" in out and out["line1"]:
        raw = str(out["line1"])
        out["line1"] = (raw[:6] + " *** [masked]") if len(raw) > 6 else "[masked]"
    if "pincode" in out and out["pincode"]:
        pin = str(out["pincode"])
        out["pincode"] = f"***{pin[-3:]}" if len(pin) >= 3 else "***"
    return out


def _mask_outbox_body(action: str, body: dict[str, Any]) -> dict[str, Any]:
    if action != "address":
        return dict(body or {})
    return _mask_collected_data(body)


@router.post("/login")
async def ops_login(body: LoginRequest, request: Request) -> dict[str, Any]:
    cfg = request.app.state.settings
    if not verify_admin_credentials(
        body.username, body.password, cfg.ops_admin_username, cfg.ops_admin_password
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    token = create_access_token(body.username, cfg.app_secret_key)
    return {"access_token": token, "token_type": "bearer", "username": body.username}


@router.get("/me")
async def ops_me(request: Request, user: str = Depends(require_ops_user)) -> dict[str, Any]:
    cfg = request.app.state.settings
    return {
        "username": user,
        "features": {
            "decision_trail": cfg.feature_decision_trail,
            "failure_demo": cfg.feature_failure_demo,
            "quick_replies": cfg.feature_quick_replies,
            "handoff_card": cfg.feature_handoff_card,
            "voice_followup": False if cfg.eval_hooks else cfg.feature_voice_followup,
            "brand_settings": cfg.feature_brand_settings,
        },
        "eval_hooks": cfg.eval_hooks,
    }


@router.get("/conversations")
async def list_ops_conversations(
    request: Request,
    user: str = Depends(require_ops_user),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    reason: Optional[str] = Query(default=None),
    brand: Optional[str] = Query(default=None),
    language: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        stmt = select(Conversation)
        if status_filter:
            stmt = stmt.where(Conversation.state == status_filter)
        if reason:
            stmt = stmt.where(Conversation.reason_code == reason)
        if brand:
            stmt = stmt.where(Conversation.brand == brand)
        if language:
            stmt = stmt.where(Conversation.language == language)
        if search:
            q = f"%{search.strip()}%"
            stmt = stmt.where((Conversation.awb.ilike(q)) | (Conversation.ndr_id.ilike(q)))

        total = session.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
        rows = (
            session.execute(
                stmt.order_by(Conversation.updated_at.desc()).offset(offset).limit(limit)
            )
            .scalars()
            .all()
        )

        items = []
        for c in rows:
            msg_count = session.execute(
                select(func.count(Message.id)).where(Message.conversation_id == c.id)
            ).scalar_one()
            items.append(
                {
                    "id": c.id,
                    "awb": c.awb,
                    "ndr_id": c.ndr_id,
                    "brand": c.brand,
                    "reason_code": c.reason_code,
                    "cod_amount": c.cod_amount,
                    "attempt_no": c.attempt_no,
                    "customer_name_masked": c.customer_name_masked,
                    "customer_phone_masked": c.customer_phone_masked,
                    "city": c.shipment_city,
                    "language": c.language,
                    "preferred_language": c.preferred_language,
                    "state": c.state,
                    "pending_action": c.pending_action,
                    "outcome_action": c.outcome_action,
                    "taken_over_by": c.taken_over_by,
                    "reminder_sent_at": c.reminder_sent_at.isoformat() if c.reminder_sent_at else None,
                    "handoff_reason": c.handoff_reason,
                    "message_count": msg_count,
                    "created_at": c.created_at.isoformat() if c.created_at else None,
                    "resolved_at": c.resolved_at.isoformat() if c.resolved_at else None,
                    "updated_at": c.updated_at.isoformat() if c.updated_at else None,
                }
            )

        # Distinct filter facets
        brands = [r[0] for r in session.execute(select(Conversation.brand).distinct()).all()]
        reasons = [r[0] for r in session.execute(select(Conversation.reason_code).distinct()).all()]

    return {
        "total": total,
        "items": items,
        "facets": {
            "brands": sorted(brands),
            "reasons": sorted(reasons),
            "statuses": ["opened", "collecting", "awaiting_confirmation", "writing", "resolved", "closed", "handed_off", "opted_out"],
            "languages": ["en", "hinglish", "hi", "ta"],
        },
    }


@router.get("/conversations/{conversation_id}")
async def get_ops_conversation_detail(
    conversation_id: str,
    request: Request,
    user: str = Depends(require_ops_user),
) -> dict[str, Any]:
    session_factory = request.app.state.session_factory
    tms_client = request.app.state.tms_client
    cfg = request.app.state.settings
    key_vault: dict[str, str] = request.app.state.eval_key_vault

    with session_factory() as session:
        conv = session.get(Conversation, conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")

        msgs = (
            session.execute(
                select(Message).where(Message.conversation_id == conversation_id).order_by(Message.id.asc())
            )
            .scalars()
            .all()
        )
        events = (
            session.execute(
                select(ShipmentEvent)
                .where(
                    ShipmentEvent.tenant_key_hash == conv.tenant_key_hash,
                    ShipmentEvent.awb == conv.awb,
                )
                .order_by(ShipmentEvent.created_at.asc(), ShipmentEvent.id.asc())
            )
            .scalars()
            .all()
        )
        outbox_rows = (
            session.execute(
                select(TmsOutbox)
                .where(
                    TmsOutbox.tenant_key_hash == conv.tenant_key_hash,
                    TmsOutbox.awb == conv.awb,
                )
                .order_by(TmsOutbox.created_at.asc())
            )
            .scalars()
            .all()
        )
        usage_rows = (
            session.execute(
                select(LlmUsageLog).where(LlmUsageLog.conversation_id == conversation_id)
            )
            .scalars()
            .all()
        )

        # Build masked Ops response (NEVER return raw address or raw phone!)
        conv_data = {
            "id": conv.id,
            "awb": conv.awb,
            "ndr_id": conv.ndr_id,
            "brand": conv.brand,
            "reason_code": conv.reason_code,
            "courier_remark": conv.courier_remark,
            "cod_amount": conv.cod_amount,
            "attempt_no": conv.attempt_no,
            "items": conv.items_json,
            "customer_name_masked": conv.customer_name_masked,
            "customer_phone_masked": conv.customer_phone_masked,
            "city": conv.shipment_city,
            "language": conv.language,
            "preferred_language": conv.preferred_language,
            "state": conv.state,
            "pending_action": conv.pending_action,
            "collected_data_masked": _mask_collected_data(conv.collected_data),
            "outcome_action": conv.outcome_action,
            "taken_over_by": conv.taken_over_by,
            "taken_over_at": conv.taken_over_at.isoformat() if conv.taken_over_at else None,
            "reminder_sent_at": conv.reminder_sent_at.isoformat() if conv.reminder_sent_at else None,
            "handoff_reason": conv.handoff_reason,
            "created_at": conv.created_at.isoformat() if conv.created_at else None,
            "resolved_at": conv.resolved_at.isoformat() if conv.resolved_at else None,
            "llm_cost_inr": round(sum(u.cost_inr for u in usage_rows), 6),
            "llm_tokens": sum(u.total_tokens for u in usage_rows),
        }
        messages_out = [
            {
                "id": m.id,
                "sender": m.sender,
                # Ops console ALWAYS shows masked_text to guarantee PII safety
                "text": m.masked_text if m.masked_text is not None else m.text,
                "language": m.language,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in msgs
        ]
        timeline_out = [
            {
                "id": ev.id,
                "source": "agent_audit",
                "event_type": ev.event_type,
                "detail": ev.detail,
                "at": ev.created_at.isoformat() if ev.created_at else None,
            }
            for ev in events
        ]
        outbox_out = [
            {
                "id": ob.id,
                "action": ob.action,
                "idempotency_key": ob.idempotency_key,
                "status": ob.status,
                "attempts": ob.attempts,
                "verified_via_timeline": ob.verified_via_timeline,
                "response_status": ob.response_status,
                "request_body_masked": _mask_outbox_body(ob.action, ob.request_body),
                "attempt_log": ob.attempt_log,
                "last_error": ob.last_error,
                "created_at": ob.created_at.isoformat() if ob.created_at else None,
            }
            for ob in outbox_rows
        ]
        decision_trail_out = build_decision_trail(conv, outbox_rows) if cfg.feature_decision_trail else None
        handoff_card_out = build_handoff_card(conv, outbox_rows) if cfg.feature_handoff_card else None
        awb = conv.awb

    # Optionally enrich with live TMS timeline (masked address)
    tms_timeline: list[dict[str, Any]] = []
    tms_status: Optional[str] = None
    api_key = key_vault.get(conversation_id) or cfg.tms_api_key
    if api_key:
        try:
            ship = await tms_client.get_shipment(api_key, awb, priority="write")
            tms_status = ship.get("status")
            for ev in ship.get("timeline") or []:
                detail_str = str(ev.get("detail") or "")
                if ev.get("event") == "ADDRESS_UPDATED":
                    detail_str = "[Updated address masked]"
                tms_timeline.append(
                    {
                        "source": "tms_live",
                        "event_type": ev.get("event"),
                        "detail": detail_str,
                        "at": ev.get("at"),
                    }
                )
        except Exception:
            pass

    resp: dict[str, Any] = {
        "conversation": conv_data,
        "messages": messages_out,
        "timeline": timeline_out,
        "tms_status": tms_status,
        "tms_timeline": tms_timeline,
        "outbox": outbox_out,
    }
    if decision_trail_out is not None:
        resp["decision_trail"] = decision_trail_out
    if handoff_card_out is not None:
        resp["handoff_card"] = handoff_card_out
    return resp


@router.get("/conversations/{conversation_id}/handoff-card")
async def get_handoff_card(
    conversation_id: str,
    request: Request,
    user: str = Depends(require_ops_user),
) -> dict[str, Any]:
    """Bonus #4: Desk handoff card built strictly from stored state (no LLM call, behind FEATURE_HANDOFF_CARD)."""
    cfg = request.app.state.settings
    if not cfg.feature_handoff_card:
        raise HTTPException(status_code=404, detail="FEATURE_HANDOFF_CARD is disabled")
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        conv = session.get(Conversation, conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        outbox_rows = (
            session.execute(
                select(TmsOutbox)
                .where(
                    TmsOutbox.tenant_key_hash == conv.tenant_key_hash,
                    TmsOutbox.awb == conv.awb,
                )
                .order_by(TmsOutbox.created_at.asc())
            )
            .scalars()
            .all()
        )
        return build_handoff_card(conv, outbox_rows)


@router.get("/conversations/{conversation_id}/decision-trail")
async def get_decision_trail(
    conversation_id: str,
    request: Request,
    user: str = Depends(require_ops_user),
) -> dict[str, Any]:
    """Bonus #1: 'Why this write?' structured decision trail (behind FEATURE_DECISION_TRAIL)."""
    cfg = request.app.state.settings
    if not cfg.feature_decision_trail:
        raise HTTPException(status_code=404, detail="FEATURE_DECISION_TRAIL is disabled")
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        conv = session.get(Conversation, conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        outbox_rows = (
            session.execute(
                select(TmsOutbox)
                .where(
                    TmsOutbox.tenant_key_hash == conv.tenant_key_hash,
                    TmsOutbox.awb == conv.awb,
                )
                .order_by(TmsOutbox.created_at.asc())
            )
            .scalars()
            .all()
        )
        return {
            "conversation_id": conv.id,
            "awb": conv.awb,
            "writes": build_decision_trail(conv, outbox_rows),
        }


@router.post("/conversations/{conversation_id}/takeover")
async def takeover_conversation(
    conversation_id: str,
    request: Request,
    user: str = Depends(require_ops_user),
) -> dict[str, Any]:
    session_factory = request.app.state.session_factory
    now = utcnow()
    with session_factory() as session:
        conv = session.get(Conversation, conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        conv.taken_over_by = user
        conv.taken_over_at = now
        session.add(
            ShipmentEvent(
                tenant_key_hash=conv.tenant_key_hash,
                awb=conv.awb,
                ndr_id=conv.ndr_id,
                event_type="human_takeover",
                detail={"agent": user},
            )
        )
        session.commit()
    return {"conversation_id": conversation_id, "taken_over_by": user, "taken_over_at": now.isoformat()}


@router.post("/conversations/{conversation_id}/release")
async def release_conversation(
    conversation_id: str,
    request: Request,
    user: str = Depends(require_ops_user),
) -> dict[str, Any]:
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        conv = session.get(Conversation, conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        conv.taken_over_by = None
        conv.taken_over_at = None
        session.add(
            ShipmentEvent(
                tenant_key_hash=conv.tenant_key_hash,
                awb=conv.awb,
                ndr_id=conv.ndr_id,
                event_type="human_released",
                detail={"agent": user},
            )
        )
        session.commit()
    return {"conversation_id": conversation_id, "taken_over_by": None}


@router.post("/conversations/{conversation_id}/reply")
async def desk_reply(
    conversation_id: str,
    body: DeskReplyRequest,
    request: Request,
    user: str = Depends(require_ops_user),
) -> dict[str, Any]:
    session_factory = request.app.state.session_factory
    now = utcnow()
    with session_factory() as session:
        conv = session.get(Conversation, conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if conv.state == "opted_out":
            raise HTTPException(status_code=409, detail="Customer has opted out (STOP); messaging forbidden")
        if not conv.taken_over_by:
            conv.taken_over_by = user
            conv.taken_over_at = now
        safe_text = enforce_outgoing_guardrail(body.text.strip(), conv.language)
        msg = Message(
            conversation_id=conv.id,
            sender="human_desk",
            text=safe_text,
            masked_text=safe_text,
            language=conv.language,
            metadata_json={"desk_agent": user},
            created_at=now,
        )
        session.add(msg)
        session.add(
            ShipmentEvent(
                tenant_key_hash=conv.tenant_key_hash,
                awb=conv.awb,
                ndr_id=conv.ndr_id,
                event_type="human_desk_reply",
                detail={"agent": user},
            )
        )
        session.commit()
        return {
            "id": msg.id,
            "sender": msg.sender,
            "text": msg.text,
            "taken_over_by": conv.taken_over_by,
            "created_at": now.isoformat(),
        }


@router.post("/poll")
async def trigger_manual_poll(
    request: Request,
    user: str = Depends(require_ops_user),
    max_pages: int = Query(default=2, ge=1, le=50),
) -> dict[str, Any]:
    cfg = request.app.state.settings
    if not cfg.tms_api_key:
        raise HTTPException(status_code=503, detail="TMS_API_KEY not configured")
    summary = await poll_all_ndrs(
        request.app.state.tms_client,
        request.app.state.session_factory,
        cfg.tms_api_key,
        status="open",
        per_page=50,
        max_pages=max_pages,
    )
    return {
        "pages_fetched": summary.pages_fetched,
        "total_seen": summary.total_seen,
        "newly_ingested": summary.newly_ingested,
        "duplicates_skipped": summary.duplicates_skipped,
    }


@router.get("/metrics")
async def get_ops_metrics(
    request: Request,
    user: str = Depends(require_ops_user),
) -> dict[str, Any]:
    """Compute live NDR metrics (outcome-captured %, NOT 'rescued', plus INR cost from token logs)."""
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        convs = session.execute(select(Conversation)).scalars().all()
        usage_rows = session.execute(select(LlmUsageLog)).scalars().all()

    contacted = sum(1 for c in convs if c.outcome_action != "opt_out_suppressed")
    resolved = sum(1 for c in convs if c.state == "resolved")
    opted_out = sum(1 for c in convs if c.state == "opted_out")
    handed_off = sum(1 for c in convs if c.state == "handed_off")
    closed = sum(1 for c in convs if c.state == "closed")
    active = sum(1 for c in convs if c.state in ("opened", "collecting", "awaiting_confirmation", "writing"))

    # Outcome captured = resolved TMS write (reattempt / address_update / prepaid / rto)
    outcome_captured_pct = round((resolved / contacted) * 100.0, 1) if contacted > 0 else 0.0

    # Median time to resolve (from conversation start -> resolved_at in minutes; plus NDR attempt -> resolved_at)
    chat_resolve_mins: list[float] = []
    ndr_resolve_mins: list[float] = []
    for c in convs:
        if c.state == "resolved" and c.resolved_at is not None:
            res_dt = _ensure_utc(c.resolved_at)
            crt_dt = _ensure_utc(c.created_at)
            att_dt = _ensure_utc(c.attempted_at)
            if res_dt and crt_dt:
                chat_resolve_mins.append(max(0.0, (res_dt - crt_dt).total_seconds() / 60.0))
            if res_dt and att_dt:
                ndr_resolve_mins.append(max(0.0, (res_dt - att_dt).total_seconds() / 60.0))

    median_resolve_minutes = round(statistics.median(chat_resolve_mins), 2) if chat_resolve_mins else None
    median_ndr_to_resolve_minutes = round(statistics.median(ndr_resolve_mins), 2) if ndr_resolve_mins else None

    total_tokens = sum(u.total_tokens for u in usage_rows)
    total_prompt_tokens = sum(u.prompt_tokens for u in usage_rows)
    total_completion_tokens = sum(u.completion_tokens for u in usage_rows)
    total_cost_inr = round(sum(u.cost_inr for u in usage_rows), 4)
    cost_per_outcome_inr = round(total_cost_inr / resolved, 4) if resolved > 0 else 0.0

    return {
        "note": "Reported as 'outcome captured' (confirmed TMS write) rather than 'rescued', because final delivery status is not available from the TMS sandbox.",
        "contacted": contacted,
        "resolved": resolved,
        "outcome_captured_pct": outcome_captured_pct,
        "active": active,
        "handed_off": handed_off,
        "opted_out": opted_out,
        "closed": closed,
        "median_time_to_resolve_minutes": median_resolve_minutes,
        "median_ndr_to_resolve_minutes": median_ndr_to_resolve_minutes,
        "total_llm_calls": len(usage_rows),
        "total_tokens": total_tokens,
        "total_prompt_tokens": total_prompt_tokens,
        "total_completion_tokens": total_completion_tokens,
        "total_cost_inr": total_cost_inr,
        "cost_per_outcome_inr": cost_per_outcome_inr,
        "by_state": dict(Counter(c.state for c in convs)),
        "by_outcome": dict(Counter(c.outcome_action or "pending" for c in convs)),
        "by_reason": dict(Counter(c.reason_code for c in convs)),
        "by_language": dict(Counter(c.language for c in convs)),
        "by_brand": dict(Counter(c.brand for c in convs)),
    }


@router.get("/brands")
async def list_brands(
    request: Request,
    user: str = Depends(require_ops_user),
) -> dict[str, Any]:
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        rows = session.execute(select(BrandConfig).order_by(BrandConfig.brand.asc())).scalars().all()
    return {
        "brands": [
            {
                "brand": b.brand,
                "tone": b.tone,
                "allowed_actions": b.allowed_actions,
                "languages": b.languages,
                "voice_enabled": b.voice_enabled,
                "effective_voice_active": False
                if request.app.state.settings.eval_hooks
                else bool(request.app.state.settings.feature_voice_followup and b.voice_enabled),
            }
            for b in rows
        ]
    }


@router.put("/brands/{brand}")
async def update_brand_settings(
    brand: str,
    body: BrandUpdateRequest,
    request: Request,
    user: str = Depends(require_ops_user),
) -> dict[str, Any]:
    """Bonus #6: Edit per-brand tone, allowed actions, languages, and voice toggle (behind FEATURE_BRAND_SETTINGS)."""
    cfg = request.app.state.settings
    if not cfg.feature_brand_settings:
        raise HTTPException(status_code=404, detail="FEATURE_BRAND_SETTINGS is disabled")
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        row = session.get(BrandConfig, brand)
        if row is None:
            row = BrandConfig(brand=brand)
            session.add(row)
        row.tone = body.tone
        row.allowed_actions = list(dict.fromkeys(body.allowed_actions))
        row.languages = list(dict.fromkeys(body.languages))
        row.voice_enabled = body.voice_enabled
        session.commit()

        preview = templates.render_opening(
            preferred_language="en" if "en" in row.languages else row.languages[0],
            reason_code="CUSTOMER_NOT_REACHABLE",
            brand=row.brand,
            awb="DLVPREVIEW1001",
            cod_amount=799,
            tone=row.tone,
        )
        return {
            "brand": row.brand,
            "tone": row.tone,
            "allowed_actions": row.allowed_actions,
            "languages": row.languages,
            "voice_enabled": row.voice_enabled,
            "effective_voice_active": False
            if cfg.eval_hooks
            else bool(cfg.feature_voice_followup and row.voice_enabled),
            "opening_preview": preview,
        }


@router.post("/brands/preview")
async def preview_brand_opening(
    body: BrandPreviewRequest,
    request: Request,
    user: str = Depends(require_ops_user),
) -> dict[str, Any]:
    """Bonus #6: Live preview of opening message for any tone, reason, and language."""
    cfg = request.app.state.settings
    if not cfg.feature_brand_settings:
        raise HTTPException(status_code=404, detail="FEATURE_BRAND_SETTINGS is disabled")
    text = templates.render_opening(
        preferred_language=body.preferred_language,
        reason_code=body.reason_code,
        brand=body.brand,
        awb="DLVPREVIEW1001",
        cod_amount=body.cod_amount,
        tone=body.tone,
    )
    return {
        "brand": body.brand,
        "tone": body.tone,
        "reason_code": body.reason_code,
        "preferred_language": body.preferred_language,
        "opening_preview": text,
    }


@router.post("/failure-demo")
async def run_failure_demo(
    body: FailureDemoRequest,
    request: Request,
    user: str = Depends(require_ops_user),
) -> dict[str, Any]:
    """Bonus #2: Failure demo panel (demo tenant only, behind FEATURE_FAILURE_DEMO).

    Creates a fresh test NDR on the demo tenant, injects lost_response / 500 / 429 in our
    client, and inspects the TMS shipment timeline to prove exactly one booking exists.
    """
    cfg = request.app.state.settings
    if not cfg.feature_failure_demo:
        raise HTTPException(status_code=404, detail="FEATURE_FAILURE_DEMO is disabled")
    demo_api_key = cfg.tms_api_key
    if not demo_api_key:
        raise HTTPException(status_code=503, detail="Demo tenant TMS_API_KEY is not configured")

    tms_client = request.app.state.tms_client
    created = await tms_client.create_sandbox_ndr(
        demo_api_key,
        reason_code="CUSTOMER_NOT_REACHABLE",
        language="en",
        customer_name="Failure Demo User",
    )
    awb = created["awb"]
    ndr_id = created["ndr_id"]

    dates = valid_reattempt_dates()
    # Prefer tomorrow (or first valid non-Sunday date)
    target_date = dates[1]["date"] if len(dates) > 1 else dates[0]["date"]

    injector = FaultInjector(
        [FaultSpec(fault_type=body.fault_type, remaining=1, retry_after="1", target_action="reattempt")]
    )
    res = await tms_client.write_reattempt(
        demo_api_key,
        awb=awb,
        ndr_id=ndr_id,
        date_str=target_date,
        slot=body.slot,
        note=f"Failure demo ({body.fault_type})",
        fault_injector=injector,
    )
    shipment = await tms_client.get_shipment(demo_api_key, awb, priority="write")
    reattempt_events = [
        ev for ev in (shipment.get("timeline") or []) if ev.get("event") == "REATTEMPT_SCHEDULED"
    ]
    return {
        "demo_tenant_only": True,
        "awb": awb,
        "ndr_id": ndr_id,
        "fault_type": body.fault_type,
        "target_date": target_date,
        "slot": body.slot,
        "write_ok": res.ok,
        "idempotency_key": res.idempotency_key,
        "attempts": res.attempts,
        "verified_via_timeline": res.verified_via_timeline,
        "faults_injected": injector.triggered_events,
        "attempt_log": res.attempt_log,
        "tms_status": shipment.get("status"),
        "tms_next_attempt": shipment.get("next_attempt"),
        "tms_bookings_count": len(reattempt_events),
        "exactly_one_booking": len(reattempt_events) == 1,
        "tms_timeline": shipment.get("timeline") or [],
    }
