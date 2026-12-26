from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from dotenv import load_dotenv
from sqlalchemy import select

from app.db.models import NdrEvent, TmsOutbox
from app.logging_utils import SensitiveDataFilter, hash_api_key
from app.tms.client import (
    FaultInjector,
    FaultSpec,
    TMSClient,
    verify_action_in_shipment,
)
from app.tms.idempotency import make_idempotency_key
from app.tms.poller import ingest_ndr_record, poll_all_ndrs
from app.tms.rate_limiter import SharedRateLimiter

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "tms_probe_responses.json"


class StatefulFakeTMS:
    """In-memory fake matching the real probed TMS sandbox contract (including Idempotency-Key semantics)."""

    def __init__(self) -> None:
        self.shipments: dict[str, dict[str, Any]] = {}
        self.idempotency_cache: dict[str, dict[str, Any]] = {}
        self.bookings_created: dict[str, list[dict[str, Any]]] = {}
        self.post_headers_seen: list[dict[str, str]] = []
        self.fail_next_posts: list[httpx.Response | Exception] = []
        self.on_post_hook = None
        self.ndr_pages: dict[int, dict[str, Any]] = {}

    def seed_shipment(self, awb: str, city: str = "Mumbai", pincode: str = "400013") -> None:
        self.shipments[awb] = {
            "awb": awb,
            "brand": "Wakefit",
            "status": "NDR",
            "payment_mode": "COD",
            "cod_amount": 399,
            "address": {"line1": "108, Civil Lines", "city": city, "pincode": pincode},
            "next_attempt": None,
            "opted_out": False,
            "payment_link": None,
            "timeline": [
                {
                    "at": "2026-12-23T10:00:00Z",
                    "event": "DELIVERY_FAILED",
                    "detail": "CUSTOMER_NOT_REACHABLE",
                }
            ],
        }
        self.bookings_created[awb] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path

        if request.method == "GET" and path == "/v1/ndr":
            page = int(request.url.params.get("page", "1"))
            return httpx.Response(200, json=self.ndr_pages.get(page, {"data": [], "next_page": None}))

        if request.method == "GET" and path.startswith("/v1/shipments/"):
            awb = path.split("/")[-1]
            if awb not in self.shipments:
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "No such shipment"}})
            return httpx.Response(200, json=self.shipments[awb])

        if request.method == "POST" and path.startswith("/v1/shipments/"):
            parts = path.strip("/").split("/")
            awb, action = parts[2], parts[3]
            idem = request.headers.get("Idempotency-Key")
            self.post_headers_seen.append(dict(request.headers))

            if self.on_post_hook:
                self.on_post_hook(awb, action, idem)

            if self.fail_next_posts:
                nxt = self.fail_next_posts.pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt

            if idem and idem in self.idempotency_cache:
                return httpx.Response(
                    200,
                    headers={"idempotent-replay": "true"},
                    json=self.idempotency_cache[idem],
                )

            body = json.loads(request.content.decode("utf-8") or "{}")
            ship = self.shipments[awb]

            if action == "reattempt":
                ship["status"] = "REATTEMPT_SCHEDULED"
                ship["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
                ship["timeline"].append(
                    {
                        "at": "2026-12-24T06:00:00Z",
                        "event": "REATTEMPT_SCHEDULED",
                        "detail": f"{body['date']} {body['slot']}: {body.get('note', '')}",
                    }
                )
                self.bookings_created[awb].append({"action": "reattempt", "body": body})
            elif action == "address":
                ship["address"] = {
                    "line1": body["line1"],
                    "landmark": body.get("landmark", ""),
                    "city": body["city"],
                    "pincode": body["pincode"],
                }
                ship["timeline"].append(
                    {
                        "at": "2026-12-24T06:00:00Z",
                        "event": "ADDRESS_UPDATED",
                        "detail": f"{body['line1']}, {body['pincode']}",
                    }
                )
                self.bookings_created[awb].append({"action": "address", "body": body})
            elif action == "payment-mode":
                ship["payment_mode"] = "PREPAID_PENDING"
                ship["payment_link"] = f"https://pay.dellivery.example/{awb}"
                ship["timeline"].append(
                    {
                        "at": "2026-12-24T06:00:00Z",
                        "event": "PAYMENT_LINK_SENT",
                        "detail": ship["payment_link"],
                    }
                )
                self.bookings_created[awb].append({"action": "payment_mode", "body": body})
            elif action == "rto":
                ship["status"] = "RTO_CONFIRMED"
                ship["timeline"].append(
                    {
                        "at": "2026-12-24T06:00:00Z",
                        "event": "RTO_CONFIRMED",
                        "detail": body.get("reason", ""),
                    }
                )
                self.bookings_created[awb].append({"action": "rto", "body": body})
            elif action == "opt-out":
                ship["opted_out"] = True
                ship["timeline"].append(
                    {
                        "at": "2026-12-24T06:00:00Z",
                        "event": "CUSTOMER_OPTED_OUT",
                        "detail": "",
                    }
                )
                self.bookings_created[awb].append({"action": "opt_out", "body": body})

            resp_body = {
                "awb": ship["awb"],
                "status": ship["status"],
                "next_attempt": ship["next_attempt"],
                "address": ship["address"],
                "payment_mode": ship["payment_mode"],
                "payment_link": ship["payment_link"],
                "opted_out": ship["opted_out"],
            }
            if idem:
                self.idempotency_cache[idem] = resp_body
            return httpx.Response(200, json=resp_body)

        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Unknown path"}})


def _make_client(fake_tms: StatefulFakeTMS, session_factory, fake_clock, **kwargs) -> TMSClient:
    limiter = SharedRateLimiter(
        session_factory,
        limit_per_min=25,
        poll_write_reserve=5,
        clock=fake_clock,
        sleep_fn=fake_clock.sleep,
    )
    http = httpx.AsyncClient(
        base_url="https://tms.test",
        transport=httpx.MockTransport(fake_tms.handler),
    )
    return TMSClient(
        base_url="https://tms.test",
        session_factory=session_factory,
        rate_limiter=limiter,
        http_client=http,
        base_backoff_seconds=0.1,
        max_backoff_seconds=0.8,
        jitter_seconds=0.0,
        sleep_fn=fake_clock.sleep,
        **kwargs,
    )


# === 1. Idempotency Key & Real Fixture Shape Verification ===

def test_idempotency_key_canonical_and_body_sensitive():
    k1 = make_idempotency_key("AWB1", "NDR1", "reattempt", {"date": "2026-12-25", "slot": "morning", "note": ""})
    k2 = make_idempotency_key("AWB1", "NDR1", "reattempt", {"note": "", "slot": "morning", "date": "2026-12-25"})
    k3 = make_idempotency_key("AWB1", "NDR1", "reattempt", {"date": "2026-12-25", "slot": "evening", "note": ""})
    k4 = make_idempotency_key("AWB1", "NDR2", "reattempt", {"date": "2026-12-25", "slot": "morning", "note": ""})

    assert k1 == k2
    assert len(k1) == 64
    assert k1 != k3
    assert k1 != k4


def test_real_probed_fixtures_timeline_verification():
    fixtures = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    # Confirm real sandbox silently replays old body when key is reused with different body
    assert fixtures["reattempt_same_key_same_body"]["headers"].get("idempotent-replay") == "true"
    assert fixtures["reattempt_same_key_diff_body"]["headers"].get("idempotent-replay") == "true"
    assert fixtures["reattempt_same_key_diff_body"]["body"]["next_attempt"]["slot"] == "morning"

    before = fixtures["get_shipment_before"]["body"]
    assert not verify_action_in_shipment(before, "reattempt", {"date": "2026-12-25", "slot": "morning"})
    assert not verify_action_in_shipment(before, "rto", {"reason": "CUSTOMER_REFUSED"})
    assert not verify_action_in_shipment(before, "opt_out", {})

    assert verify_action_in_shipment(
        fixtures["get_shipment_after_reattempt"]["body"],
        "reattempt",
        {"date": "2026-12-25", "slot": "morning", "note": "probe test"},
    )
    assert verify_action_in_shipment(
        fixtures["get_shipment_after_address"]["body"],
        "address",
        {
            "line1": "Flat 302, Shanti Apartments",
            "landmark": "SBI ATM",
            "city": "Bengaluru",
            "pincode": "560038",
        },
    )
    assert verify_action_in_shipment(
        fixtures["get_shipment_after_prepaid"]["body"],
        "payment_mode",
        {"mode": "prepaid"},
    )
    assert verify_action_in_shipment(
        fixtures["get_shipment_after_rto"]["body"],
        "rto",
        {"reason": "CUSTOMER_REFUSED"},
    )
    assert verify_action_in_shipment(
        fixtures["get_shipment_after_optout"]["body"],
        "opt_out",
        {},
    )


# === 2. Outbox Stored BEFORE Network Send ===

async def test_outbox_persisted_before_http_send(db_session_factory, fake_clock):
    fake_tms = StatefulFakeTMS()
    fake_tms.seed_shipment("AWB_OUTBOX")
    seen_before_send = []

    def inspect_db_mid_request(awb, action, idem):
        with db_session_factory() as session:
            row = session.execute(
                select(TmsOutbox).where(TmsOutbox.idempotency_key == idem)
            ).scalar_one_or_none()
            seen_before_send.append((row is not None, row.status if row else None))

    fake_tms.on_post_hook = inspect_db_mid_request
    client = _make_client(fake_tms, db_session_factory, fake_clock)
    res = await client.write_reattempt(
        "key-1", awb="AWB_OUTBOX", ndr_id="NDR1", date_str="2026-12-25", slot="morning"
    )
    assert res.ok is True
    assert seen_before_send == [(True, "sending")]
    assert len(fake_tms.bookings_created["AWB_OUTBOX"]) == 1


# === 3. Fault Injection: Write Succeeds on Server but Response Is Lost ===

async def test_fault_lost_response_after_server_write_verifies_timeline_no_double_booking(
    db_session_factory, fake_clock
):
    fake_tms = StatefulFakeTMS()
    fake_tms.seed_shipment("AWB_LOST")
    injector = FaultInjector([FaultSpec(fault_type="lost_response", remaining=1)])
    client = _make_client(fake_tms, db_session_factory, fake_clock, fault_injector=injector)

    res = await client.write_reattempt(
        "key-1", awb="AWB_LOST", ndr_id="NDR_LOST", date_str="2026-12-25", slot="evening"
    )

    assert res.ok is True
    assert res.verified_via_timeline is True
    assert len(fake_tms.bookings_created["AWB_LOST"]) == 1
    assert len(fake_tms.post_headers_seen) == 1  # No duplicate POST needed!


async def test_fault_network_timeout_before_server_receives_retries_with_same_key(
    db_session_factory, fake_clock
):
    fake_tms = StatefulFakeTMS()
    fake_tms.seed_shipment("AWB_TO")
    fake_tms.fail_next_posts = [httpx.ConnectTimeout("connection dropped before write")]
    client = _make_client(fake_tms, db_session_factory, fake_clock)

    res = await client.write_reattempt(
        "key-1", awb="AWB_TO", ndr_id="NDR_TO", date_str="2026-12-25", slot="afternoon"
    )

    assert res.ok is True
    assert res.verified_via_timeline is False
    assert res.attempts == 2
    assert len(fake_tms.bookings_created["AWB_TO"]) == 1
    # Exact same Idempotency-Key reused across retry
    keys = [h["idempotency-key"] for h in fake_tms.post_headers_seen]
    assert len(keys) == 2 and keys[0] == keys[1] == res.idempotency_key


# === 4. Fault Injection: HTTP 500 with Exponential Backoff ===

async def test_fault_500_retries_with_same_key_and_single_booking(db_session_factory, fake_clock):
    fake_tms = StatefulFakeTMS()
    fake_tms.seed_shipment("AWB_500")
    fake_tms.fail_next_posts = [
        httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "boom 1"}}),
        httpx.Response(502, json={"error": {"code": "BAD_GATEWAY", "message": "boom 2"}}),
    ]
    client = _make_client(fake_tms, db_session_factory, fake_clock)

    res = await client.write_reattempt(
        "key-1", awb="AWB_500", ndr_id="NDR_500", date_str="2026-12-25", slot="morning"
    )

    assert res.ok is True
    assert res.attempts == 3
    assert len(fake_tms.bookings_created["AWB_500"]) == 1
    keys = [h["idempotency-key"] for h in fake_tms.post_headers_seen]
    assert len(set(keys)) == 1
    assert fake_clock.slept == [0.1, 0.2]  # Exponential backoff


# === 5. Fault Injection: HTTP 429 Honors Retry-After Across Workers ===

async def test_fault_429_honors_retry_after_and_single_booking(db_session_factory, fake_clock):
    fake_tms = StatefulFakeTMS()
    fake_tms.seed_shipment("AWB_429")
    fake_tms.fail_next_posts = [
        httpx.Response(429, headers={"Retry-After": "7"}, json={"error": {"code": "RATE_LIMITED"}}),
    ]
    client = _make_client(fake_tms, db_session_factory, fake_clock)

    start = fake_clock.now
    res = await client.write_reattempt(
        "key-1", awb="AWB_429", ndr_id="NDR_429", date_str="2026-12-25", slot="evening"
    )

    assert res.ok is True
    assert res.attempts == 2
    assert len(fake_tms.bookings_created["AWB_429"]) == 1
    assert (fake_clock.now - start).total_seconds() >= 7.0
    keys = [h["idempotency-key"] for h in fake_tms.post_headers_seen]
    assert len(set(keys)) == 1


# === 6. Fault Injection: Duplicate & Concurrent Messages → Exactly One Booking ===

async def test_duplicate_and_concurrent_writes_produce_exactly_one_booking(
    db_session_factory, fake_clock
):
    fake_tms = StatefulFakeTMS()
    fake_tms.seed_shipment("AWB_CONC")
    client = _make_client(fake_tms, db_session_factory, fake_clock)

    # 5 concurrent writes for identical confirmation
    results = await asyncio.gather(
        *[
            client.write_reattempt(
                "key-1", awb="AWB_CONC", ndr_id="NDR_CONC", date_str="2026-12-25", slot="morning"
            )
            for _ in range(5)
        ]
    )
    # Plus one more sequential duplicate
    dup_res = await client.write_reattempt(
        "key-1", awb="AWB_CONC", ndr_id="NDR_CONC", date_str="2026-12-25", slot="morning"
    )

    assert all(r.ok for r in results)
    assert dup_res.ok is True and dup_res.deduplicated is True
    assert len(fake_tms.bookings_created["AWB_CONC"]) == 1
    assert len(fake_tms.post_headers_seen) == 1


# === 7. Shared Rate Limiter: 25/min Across Workers & Writes Before Polling ===

async def test_shared_rate_limiter_25_per_min_across_workers(db_session_factory, fake_clock):
    worker_a = SharedRateLimiter(
        db_session_factory, limit_per_min=25, poll_write_reserve=0, clock=fake_clock, sleep_fn=fake_clock.sleep
    )
    worker_b = SharedRateLimiter(
        db_session_factory, limit_per_min=25, poll_write_reserve=0, clock=fake_clock, sleep_fn=fake_clock.sleep
    )

    start = fake_clock.now
    for i in range(25):
        limiter = worker_a if i % 2 == 0 else worker_b
        await limiter.acquire("shared-key", priority="write")

    # 25 calls completed immediately within the same minute
    assert fake_clock.now == start

    # 26th call MUST wait until the 60s window expires
    await worker_b.acquire("shared-key", priority="write")
    assert (fake_clock.now - start).total_seconds() >= 60.0

    # A different API key has an independent budget and does not wait
    other_start = fake_clock.now
    await worker_a.acquire("different-key", priority="write")
    assert fake_clock.now == other_start


async def test_rate_limiter_writes_go_before_polling(db_session_factory):
    order: list[str] = []
    limiter = SharedRateLimiter(db_session_factory, limit_per_min=25, poll_write_reserve=5)

    async def poll_task():
        await limiter.acquire("prio-key", priority="poll")
        order.append("poll")

    async with limiter.write_priority("prio-key"):
        t = asyncio.create_task(poll_task())
        await asyncio.sleep(0.08)  # Poll must remain blocked while write_priority is active
        assert order == []
        await limiter.acquire("prio-key", priority="write")
        order.append("write")

    await t
    assert order == ["write", "poll"]


# === 8. Poller Pagination & Deduplication (No Raw Phone Stored) ===

async def test_poller_fetches_all_pages_dedupes_and_masks_pii(db_session_factory, fake_clock):
    fake_tms = StatefulFakeTMS()
    evt1 = {
        "ndr_id": "NDR_P1",
        "awb": "AWB_P1",
        "brand": "boAt",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "courier_remark": "Phone off",
        "attempt_no": 1,
        "attempted_at": "2026-12-24T01:00:00Z",
        "payment_mode": "COD",
        "cod_amount": 599,
        "customer": {"name": "Kavya Sharma", "phone": "9876543210", "preferred_language": "en"},
        "address": {"line1": "10 MG Road", "city": "Mumbai", "pincode": "400001"},
        "items": [{"sku": "S1", "name": "Earbuds", "qty": 1}],
    }
    evt2 = {**evt1, "ndr_id": "NDR_P2", "awb": "AWB_P2"}
    evt3 = {**evt1, "ndr_id": "NDR_P3", "awb": "AWB_P3"}
    fake_tms.ndr_pages = {
        1: {"data": [evt1, evt2], "page": 1, "per_page": 2, "total": 3, "next_page": 2},
        2: {"data": [evt2, evt3], "page": 2, "per_page": 2, "total": 3, "next_page": None},
    }

    client = _make_client(fake_tms, db_session_factory, fake_clock)
    summary = await poll_all_ndrs(client, db_session_factory, "poll-key", per_page=2)

    assert summary.pages_fetched == 2
    assert summary.total_seen == 4
    assert summary.newly_ingested == 3
    assert summary.duplicates_skipped == 1

    # Webhook delivering an already-polled ndr_id is deduped cleanly
    _, created = ingest_ndr_record(db_session_factory, "poll-key", evt1, source="webhook")
    assert created is False

    # Verify raw phone is NOT persisted anywhere in ndr_events
    with db_session_factory() as session:
        rows = session.execute(select(NdrEvent)).scalars().all()
        assert len(rows) == 3
        for r in rows:
            assert "9876543210" not in r.customer_phone_masked
            assert r.customer_phone_masked == "******3210"
            assert r.customer_name_masked == "K**** S****"
            assert len(r.customer_phone_hash) == 64


# === 9. Sensitive Log Redaction ===

def test_log_filter_redacts_api_keys_and_phones():
    filt = SensitiveDataFilter()
    rec = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Auth Bearer sk_live_1234567890abcdef phone 9876543210 api_key=mysecretkey12345",
        args=(),
        exc_info=None,
    )
    filt.filter(rec)
    assert "sk_live_1234567890abcdef" not in rec.msg
    assert "mysecretkey12345" not in rec.msg
    assert "9876543210" not in rec.msg
    assert "******3210" in rec.msg


# === 10. Live TMS Sandbox Fault-Recovery Integration Test ===

@pytest.mark.asyncio
async def test_live_sandbox_lost_response_recovery(db_session_factory):
    load_dotenv()
    api_key = os.getenv("TMS_API_KEY", "").strip()
    if not api_key:
        pytest.skip("TMS_API_KEY not set in .env")

    limiter = SharedRateLimiter(db_session_factory, limit_per_min=25, poll_write_reserve=5)
    client = TMSClient(
        base_url=os.getenv("TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net"),
        session_factory=db_session_factory,
        rate_limiter=limiter,
    )
    try:
        # 1. Create a fresh sandbox NDR on the real TMS
        created = await client.create_sandbox_ndr(
            api_key,
            reason_code="CUSTOMER_NOT_REACHABLE",
            language="en",
            customer_name="Live Fault Test",
        )
        awb = created["awb"]
        ndr_id = created["ndr_id"]

        # Pick valid non-Sunday IST date (tomorrow or +2)
        ist_today = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=5, minutes=30)).date()
        target = ist_today + dt.timedelta(days=1)
        if target.weekday() == 6:
            target = ist_today + dt.timedelta(days=2)

        # 2. Inject 1x 500, 1x 429, and 1x lost_response after real server write!
        injector = FaultInjector(
            [
                FaultSpec(fault_type="http_500", remaining=1),
                FaultSpec(fault_type="http_429", remaining=1, retry_after="1"),
                FaultSpec(fault_type="lost_response", remaining=1),
            ]
        )
        res = await client.write_reattempt(
            api_key,
            awb=awb,
            ndr_id=ndr_id,
            date_str=target.isoformat(),
            slot="afternoon",
            note="live fault test",
            fault_injector=injector,
        )
        assert res.ok is True
        assert res.verified_via_timeline is True
        assert res.attempts == 3  # 500 -> 429 -> real write (response lost) -> timeline verified!

        # 3. Inspect real TMS shipment timeline: MUST contain exactly ONE REATTEMPT_SCHEDULED!
        shipment = await client.get_shipment(api_key, awb)
        reattempt_events = [
            ev for ev in shipment.get("timeline", []) if ev.get("event") == "REATTEMPT_SCHEDULED"
        ]
        assert len(reattempt_events) == 1
        assert shipment["next_attempt"] == {"date": target.isoformat(), "slot": "afternoon"}
    finally:
        await client.aclose()
