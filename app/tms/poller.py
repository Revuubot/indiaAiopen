from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import NdrEvent, ShipmentEvent
from app.logging_utils import hash_api_key, hash_phone, mask_name, mask_phone
from app.tms.client import TMSClient

logger = logging.getLogger(__name__)


def _parse_iso(ts: Optional[str]) -> Optional[dt.datetime]:
    if not ts:
        return None
    try:
        if ts.endswith("Z"):
            ts = ts[:-1] + "+00:00"
        return dt.datetime.fromisoformat(ts)
    except Exception:
        return None


@dataclass
class PollSummary:
    pages_fetched: int
    total_seen: int
    newly_ingested: int
    duplicates_skipped: int


def ingest_ndr_record(
    session_factory: sessionmaker[Session],
    api_key: str,
    raw: dict[str, Any],
    *,
    source: str = "poll",
) -> tuple[NdrEvent, bool]:
    """Store an NDR event deduped on (tenant_key_hash, ndr_id). Returns (record, created).

    Never stores raw customer phone numbers or raw customer names — only masked values + phone_hash.
    """
    key_hash = hash_api_key(api_key)
    ndr_id = str(raw["ndr_id"])
    awb = str(raw["awb"])
    customer = raw.get("customer") or {}
    address = raw.get("address") or {}

    with session_factory() as session:
        existing = session.execute(
            select(NdrEvent).where(
                NdrEvent.tenant_key_hash == key_hash,
                NdrEvent.ndr_id == ndr_id,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing, False

        record = NdrEvent(
            tenant_key_hash=key_hash,
            ndr_id=ndr_id,
            awb=awb,
            brand=str(raw.get("brand") or "Unknown"),
            reason_code=str(raw.get("reason_code") or "UNKNOWN"),
            courier_remark=str(raw.get("courier_remark") or ""),
            attempt_no=int(raw.get("attempt_no") or 1),
            attempted_at=_parse_iso(raw.get("attempted_at")),
            payment_mode=str(raw.get("payment_mode") or "COD"),
            cod_amount=int(raw.get("cod_amount") or 0),
            customer_name_masked=mask_name(customer.get("name")),
            customer_phone_masked=mask_phone(customer.get("phone")),
            customer_phone_hash=hash_phone(customer.get("phone")),
            preferred_language=customer.get("preferred_language"),
            address_city=str(address.get("city") or ""),
            address_pincode=str(address.get("pincode") or ""),
            items_json=list(raw.get("items") or []),
            tms_status=str(raw.get("status") or "open"),
            source=source,
        )
        session.add(record)
        session.add(
            ShipmentEvent(
                tenant_key_hash=key_hash,
                awb=awb,
                ndr_id=ndr_id,
                event_type="ndr_ingested",
                detail={
                    "source": source,
                    "reason_code": record.reason_code,
                    "brand": record.brand,
                    "attempt_no": record.attempt_no,
                },
            )
        )
        try:
            session.commit()
            return record, True
        except IntegrityError:
            session.rollback()
            existing = session.execute(
                select(NdrEvent).where(
                    NdrEvent.tenant_key_hash == key_hash,
                    NdrEvent.ndr_id == ndr_id,
                )
            ).scalar_one()
            return existing, False


async def poll_all_ndrs(
    client: TMSClient,
    session_factory: sessionmaker[Session],
    api_key: str,
    *,
    status: str = "open",
    per_page: int = 50,
    max_pages: int = 200,
) -> PollSummary:
    """Poll all pages of GET /v1/ndr until next_page is null, deduping on ndr_id."""
    page: Optional[int] = 1
    pages_fetched = 0
    total_seen = 0
    newly_ingested = 0
    duplicates_skipped = 0

    while page is not None and pages_fetched < max_pages:
        payload = await client.list_ndrs(
            api_key,
            status=status,
            page=page,
            per_page=per_page,
            priority="poll",
        )
        pages_fetched += 1
        items = payload.get("data") or []
        for raw in items:
            total_seen += 1
            _, created = ingest_ndr_record(session_factory, api_key, raw, source="poll")
            if created:
                newly_ingested += 1
            else:
                duplicates_skipped += 1
        page = payload.get("next_page")

    return PollSummary(
        pages_fetched=pages_fetched,
        total_seen=total_seen,
        newly_ingested=newly_ingested,
        duplicates_skipped=duplicates_skipped,
    )
