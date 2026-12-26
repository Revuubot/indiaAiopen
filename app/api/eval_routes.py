from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.tms.client import TMSClientError


class EvalOpenRequest(BaseModel):
    awb: str = Field(..., min_length=1)
    tms_api_key: str = Field(..., min_length=1)


class EvalMessageRequest(BaseModel):
    text: str


class EvalMessageOut(BaseModel):
    text: str


class EvalOpenResponse(BaseModel):
    conversation_id: str
    messages: list[EvalMessageOut]


class EvalTurnResponse(BaseModel):
    messages: list[EvalMessageOut]


router = APIRouter(prefix="/api/eval", tags=["eval"])


@router.post("/conversations", response_model=EvalOpenResponse)
async def eval_open_conversation(body: EvalOpenRequest, request: Request) -> EvalOpenResponse:
    engine = request.app.state.engine
    key_vault: dict[str, str] = request.app.state.eval_key_vault
    try:
        res = await engine.open_conversation_for_awb(
            awb=body.awb.strip(),
            tms_api_key=body.tms_api_key.strip(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except TMSClientError as exc:
        raise HTTPException(status_code=exc.status_code or 502, detail=str(exc))

    key_vault[res.conversation_id] = body.tms_api_key.strip()
    return EvalOpenResponse(
        conversation_id=res.conversation_id,
        messages=[EvalMessageOut(text=m["text"]) for m in res.messages],
    )


@router.post("/conversations/{conversation_id}/messages", response_model=EvalTurnResponse)
async def eval_send_message(
    conversation_id: str,
    body: EvalMessageRequest,
    request: Request,
) -> EvalTurnResponse:
    engine = request.app.state.engine
    key_vault: dict[str, str] = request.app.state.eval_key_vault
    settings = request.app.state.settings

    tms_api_key = key_vault.get(conversation_id) or settings.tms_api_key
    if not tms_api_key:
        raise HTTPException(status_code=400, detail="Missing TMS API key for conversation")

    try:
        res = await engine.handle_customer_message(
            conversation_id=conversation_id,
            text=body.text,
            tms_api_key=tms_api_key,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Conversation not found")

    return EvalTurnResponse(messages=[EvalMessageOut(text=m["text"]) for m in res.messages])
