from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class TmsRateLimitState(Base):
    """Per-API-key shared rate-limiter coordination row (Postgres row-locked across workers)."""

    __tablename__ = "tms_rate_limit_state"

    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    blocked_until: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    pending_writes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class TmsRateLimitHit(Base):
    """Sliding 60s window call log per API key shared across all workers."""

    __tablename__ = "tms_rate_limit_hits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    called_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    priority: Mapped[str] = mapped_column(String(16), nullable=False, default="poll")

    __table_args__ = (Index("ix_tms_rl_hits_key_time", "key_hash", "called_at"),)


class TmsOutbox(Base):
    """Durable write outbox: Idempotency-Key persisted BEFORE any network write."""

    __tablename__ = "tms_outbox"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    tenant_key_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    awb: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    ndr_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    request_body: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    attempt_log: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    response_status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    response_body: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    verified_via_timeline: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (Index("ix_tms_outbox_tenant_awb", "tenant_key_hash", "awb"),)


class NdrEvent(Base):
    """Deduplicated NDR events ingested via polling or webhook (no raw phone stored)."""

    __tablename__ = "ndr_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_key_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    ndr_id: Mapped[str] = mapped_column(String(64), nullable=False)
    awb: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    brand: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    courier_remark: Mapped[str] = mapped_column(Text, nullable=False, default="")
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    attempted_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="COD")
    cod_amount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    customer_name_masked: Mapped[str] = mapped_column(String(128), nullable=False)
    customer_phone_masked: Mapped[str] = mapped_column(String(32), nullable=False)
    customer_phone_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    preferred_language: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    address_city: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    address_pincode: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    items_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    tms_status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="poll")
    ingested_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("tenant_key_hash", "ndr_id", name="uq_ndr_events_tenant_ndr"),
        Index("ix_ndr_events_tenant_awb", "tenant_key_hash", "awb"),
    )


class ShipmentEvent(Base):
    """Per-shipment audit timeline (NDR ingested, messages, outbox writes, TMS responses)."""

    __tablename__ = "shipment_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_key_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    awb: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    ndr_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (Index("ix_shipment_events_tenant_awb_time", "tenant_key_hash", "awb", "created_at"),)


class BrandConfig(Base):
    """Per-brand settings: tone, allowed actions, supported languages, voice toggle."""

    __tablename__ = "brand_configs"

    brand: Mapped[str] = mapped_column(String(128), primary_key=True)
    tone: Mapped[str] = mapped_column(String(32), nullable=False, default="friendly")
    allowed_actions: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=lambda: ["reattempt", "address_update", "prepaid", "rto"],
    )
    languages: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=lambda: ["en", "hi", "hinglish", "ta"],
    )
    voice_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class OptedOutPhone(Base):
    """Tenant-scoped suppression list keyed by phone_hash (never stores raw phone)."""

    __tablename__ = "opted_out_phones"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_key_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    phone_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    awb: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("tenant_key_hash", "phone_hash", name="uq_opted_out_tenant_phone"),
    )


class Conversation(Base):
    """Deterministic conversation state machine record."""

    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_key_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    awb: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    ndr_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    brand: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    courier_remark: Mapped[str] = mapped_column(Text, nullable=False, default="")
    cod_amount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    items_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)

    customer_name_masked: Mapped[str] = mapped_column(String(128), nullable=False)
    customer_phone_masked: Mapped[str] = mapped_column(String(32), nullable=False)
    customer_phone_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    shipment_city: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    shipment_pincode: Mapped[str] = mapped_column(String(16), nullable=False, default="")

    preferred_language: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    language: Mapped[str] = mapped_column(String(16), nullable=False, default="hinglish", index=True)

    # State machine: opened -> collecting -> awaiting_confirmation -> writing -> resolved | closed | handed_off | opted_out
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="opened", index=True)
    pending_action: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    collected_data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    outcome_action: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    outbox_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)

    taken_over_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    taken_over_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reminder_sent_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    handoff_reason: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    decision_trail: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)

    attempted_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_agent_message_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_customer_message_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    __table_args__ = (Index("ix_conv_tenant_awb", "tenant_key_hash", "awb"),)


class Message(Base):
    """Chat message log for a conversation."""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sender: Mapped[str] = mapped_column(String(16), nullable=False)  # agent | customer | human_desk | system
    text: Mapped[str] = mapped_column(Text, nullable=False)
    masked_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    language: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class LlmUsageLog(Base):
    """Per-LLM-call token usage & INR cost accounting."""

    __tablename__ = "llm_usage_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_inr: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
