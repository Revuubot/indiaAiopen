from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.agent.bonus import build_quick_replies
from app.db.models import Conversation, Message, NdrEvent
from app.logging_utils import hash_api_key
from app.tms.client import TMSClientError
from app.tms.poller import ingest_ndr_record

router = APIRouter(prefix="/api/chat", tags=["customer-chat"])


class OpenChatRequest(BaseModel):
    awb: Optional[str] = None
    reason_code: str = "CUSTOMER_NOT_REACHABLE"
    language: Optional[str] = None
    customer_name: str = "Demo Customer"


class SendChatMessageRequest(BaseModel):
    text: str = Field(..., min_length=1)


def _serialize_customer_messages(messages: list[Message]) -> list[dict[str, Any]]:
    return [
        {
            "id": m.id,
            "sender": m.sender,
            "text": m.text,
            "language": m.language,
            "created_at": m.created_at.isoformat() if m.created_at else None,
        }
        for m in messages
    ]


@router.get("/sample-ndrs")
async def list_sample_ndrs(request: Request, limit: int = 12) -> dict[str, Any]:
    """List recent open NDRs (PII masked) for quick launch in the Customer Chat demo UI."""
    settings = request.app.state.settings
    session_factory = request.app.state.session_factory
    tms_client = request.app.state.tms_client
    api_key = settings.tms_api_key

    if not api_key:
        return {"items": []}

    key_hash = hash_api_key(api_key)
    with session_factory() as session:
        rows = (
            session.execute(
                select(NdrEvent)
                .where(NdrEvent.tenant_key_hash == key_hash)
                .order_by(NdrEvent.ingested_at.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )

    if not rows:
        try:
            payload = await tms_client.list_ndrs(api_key, status="open", page=1, per_page=min(limit, 20), priority="write")
            for raw in payload.get("data") or []:
                ingest_ndr_record(session_factory, api_key, raw, source="poll")
            with session_factory() as session:
                rows = (
                    session.execute(
                        select(NdrEvent)
                        .where(NdrEvent.tenant_key_hash == key_hash)
                        .order_by(NdrEvent.ingested_at.desc())
                        .limit(limit)
                    )
                    .scalars()
                    .all()
                )
        except Exception:
            rows = []

    return {
        "items": [
            {
                "awb": r.awb,
                "ndr_id": r.ndr_id,
                "brand": r.brand,
                "reason_code": r.reason_code,
                "cod_amount": r.cod_amount,
                "preferred_language": r.preferred_language,
                "customer_name_masked": r.customer_name_masked,
                "customer_phone_masked": r.customer_phone_masked,
                "city": r.address_city,
            }
            for r in rows
        ]
    }


@router.post("/conversations")
async def open_chat_conversation(body: OpenChatRequest, request: Request) -> dict[str, Any]:
    """Open a customer chat session for an existing AWB or create a fresh Sandbox NDR."""
    settings = request.app.state.settings
    engine = request.app.state.engine
    tms_client = request.app.state.tms_client
    session_factory = request.app.state.session_factory

    api_key = settings.tms_api_key
    if not api_key:
        raise HTTPException(status_code=503, detail="TMS_API_KEY not configured on server")

    ndr_raw: Optional[dict[str, Any]] = None
    awb = body.awb.strip() if body.awb else ""
    try:
        if not awb:
            ndr_raw = await tms_client.create_sandbox_ndr(
                api_key,
                reason_code=body.reason_code,
                language=body.language,
                customer_name=body.customer_name,
            )
            awb = ndr_raw["awb"]
        res = await engine.open_conversation_for_awb(awb=awb, tms_api_key=api_key, ndr_raw=ndr_raw)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except TMSClientError as exc:
        raise HTTPException(status_code=exc.status_code or 502, detail=str(exc))

    with session_factory() as session:
        conv = session.get(Conversation, res.conversation_id)
        msgs = (
            session.execute(
                select(Message).where(Message.conversation_id == res.conversation_id).order_by(Message.id.asc())
            )
            .scalars()
            .all()
        )
        assert conv is not None
        return {
            "conversation_id": conv.id,
            "awb": conv.awb,
            "ndr_id": conv.ndr_id,
            "brand": conv.brand,
            "reason_code": conv.reason_code,
            "cod_amount": conv.cod_amount,
            "language": conv.language,
            "preferred_language": conv.preferred_language,
            "state": conv.state,
            "taken_over_by": conv.taken_over_by,
            "quick_replies": build_quick_replies(conv, engine._clock) if settings.feature_quick_replies else [],
            "messages": _serialize_customer_messages(msgs),
        }


@router.get("/conversations/{conversation_id}")
async def get_chat_conversation(conversation_id: str, request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    engine = request.app.state.engine
    session_factory = request.app.state.session_factory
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
        return {
            "conversation_id": conv.id,
            "awb": conv.awb,
            "ndr_id": conv.ndr_id,
            "brand": conv.brand,
            "reason_code": conv.reason_code,
            "cod_amount": conv.cod_amount,
            "language": conv.language,
            "preferred_language": conv.preferred_language,
            "state": conv.state,
            "outcome_action": conv.outcome_action,
            "taken_over_by": conv.taken_over_by,
            "quick_replies": build_quick_replies(conv, engine._clock) if settings.feature_quick_replies else [],
            "messages": _serialize_customer_messages(msgs),
        }


@router.post("/conversations/{conversation_id}/messages")
async def send_chat_message(
    conversation_id: str,
    body: SendChatMessageRequest,
    request: Request,
) -> dict[str, Any]:
    settings = request.app.state.settings
    engine = request.app.state.engine
    session_factory = request.app.state.session_factory
    key_vault: dict[str, str] = request.app.state.eval_key_vault

    api_key = key_vault.get(conversation_id) or settings.tms_api_key
    if not api_key:
        raise HTTPException(status_code=503, detail="TMS_API_KEY not configured")

    try:
        res = await engine.handle_customer_message(
            conversation_id=conversation_id,
            text=body.text,
            tms_api_key=api_key,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Conversation not found")

    with session_factory() as session:
        conv = session.get(Conversation, conversation_id)
        msgs = (
            session.execute(
                select(Message).where(Message.conversation_id == conversation_id).order_by(Message.id.asc())
            )
            .scalars()
            .all()
        )
        assert conv is not None
        return {
            "conversation_id": conv.id,
            "state": conv.state,
            "language": conv.language,
            "outcome_action": conv.outcome_action,
            "taken_over_by": conv.taken_over_by,
            "quick_replies": build_quick_replies(conv, engine._clock) if settings.feature_quick_replies else [],
            "new_messages": res.messages,
            "messages": _serialize_customer_messages(msgs),
        }
