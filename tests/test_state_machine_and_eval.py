from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
from typing import Any

import httpx
import pytest
from dotenv import load_dotenv
from sqlalchemy import select

from app.agent.guardrails import violates_no_promise_policy
from app.config import Settings
from app.db.models import Conversation, LlmUsageLog
from app.llm.client import LLMClient
from app.main import create_app
from app.tms.client import TMSClient
from app.tms.rate_limiter import SharedRateLimiter


class MockTMSServer:
    """Full stateful TMS mock implementing all endpoints probed in Step 0."""

    def __init__(self) -> None:
        self.ndrs_by_awb: dict[str, dict[str, Any]] = {}
        self.shipments: dict[str, dict[str, Any]] = {}
        self.unserved_pincodes: set[str] = {"999999", "888888"}
        self.writes: list[tuple[str, str, dict[str, Any]]] = []
        self.fail_writes_status: int | None = None

    def seed_ndr(
        self,
        awb: str,
        ndr_id: str,
        *,
        reason_code: str = "CUSTOMER_NOT_REACHABLE",
        brand: str = "boAt",
        preferred_language: str | None = "en",
        phone: str = "9876543210",
        name: str = "Ravi Kumar",
        city: str = "Bengaluru",
        pincode: str = "560038",
        cod_amount: int = 799,
    ) -> None:
        self.ndrs_by_awb[awb] = {
            "ndr_id": ndr_id,
            "awb": awb,
            "brand": brand,
            "reason_code": reason_code,
            "courier_remark": "Test remark",
            "attempt_no": 1,
            "attempted_at": "2026-12-23T05:00:00Z",
            "payment_mode": "COD",
            "cod_amount": cod_amount,
            "customer": {
                "name": name,
                "phone": phone,
                "preferred_language": preferred_language,
            },
            "address": {"line1": "10 Old St", "city": city, "pincode": pincode},
            "items": [{"sku": "SKU1", "name": "Earbuds", "qty": 1}],
            "status": "open",
        }
        self.shipments[awb] = {
            "awb": awb,
            "brand": brand,
            "status": "NDR",
            "payment_mode": "COD",
            "cod_amount": cod_amount,
            "address": {"line1": "10 Old St", "city": city, "pincode": pincode},
            "next_attempt": None,
            "opted_out": False,
            "payment_link": None,
            "timeline": [{"at": "2026-12-23T05:00:00Z", "event": "DELIVERY_FAILED", "detail": reason_code}],
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/ndr":
            awb = request.url.params.get("awb")
            if awb:
                item = self.ndrs_by_awb.get(awb)
                return httpx.Response(200, json={"data": [item] if item else [], "next_page": None})
            return httpx.Response(200, json={"data": list(self.ndrs_by_awb.values()), "next_page": None})

        if request.method == "GET" and path.startswith("/v1/pincodes/"):
            pin = path.split("/")[-1]
            valid = len(pin) == 6 and pin.isdigit() and not pin.startswith("0")
            serviceable = valid and pin not in self.unserved_pincodes
            return httpx.Response(200, json={"pincode": pin, "valid": valid, "serviceable": serviceable})

        if request.method == "GET" and path.startswith("/v1/shipments/"):
            awb = path.split("/")[-1]
            if awb not in self.shipments:
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Not found"}})
            return httpx.Response(200, json=self.shipments[awb])

        if request.method == "POST" and path == "/v1/sandbox/ndr":
            body = json.loads(request.content.decode("utf-8") or "{}")
            idx = len(self.ndrs_by_awb) + 1
            awb = f"DLVDEMO{idx:05d}"
            ndr_id = f"NDRDEMO{idx:05d}"
            self.seed_ndr(
                awb,
                ndr_id,
                reason_code=body.get("reason_code", "CUSTOMER_NOT_REACHABLE"),
                preferred_language=body.get("language"),
                name=body.get("customer_name", "Demo User"),
            )
            return httpx.Response(201, json=self.ndrs_by_awb[awb])

        if request.method == "POST" and path.startswith("/v1/shipments/"):
            parts = path.strip("/").split("/")
            awb, action = parts[2], parts[3]
            if self.fail_writes_status:
                return httpx.Response(
                    self.fail_writes_status,
                    json={"error": {"code": "FAIL", "message": "Forced failure"}},
                )
            body = json.loads(request.content.decode("utf-8") or "{}")
            self.writes.append((awb, action, body))
            ship = self.shipments[awb]
            if action == "reattempt":
                ship["status"] = "REATTEMPT_SCHEDULED"
                ship["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
                ship["timeline"].append({"at": "2026-12-23T06:00:00Z", "event": "REATTEMPT_SCHEDULED", "detail": f"{body['date']} {body['slot']}"})
            elif action == "address":
                ship["address"] = body
                ship["timeline"].append({"at": "2026-12-23T06:00:00Z", "event": "ADDRESS_UPDATED", "detail": f"{body['line1']}, {body['pincode']}"})
            elif action == "payment-mode":
                ship["payment_mode"] = "PREPAID_PENDING"
                ship["payment_link"] = f"https://pay.dellivery.example/{awb}"
                ship["timeline"].append({"at": "2026-12-23T06:00:00Z", "event": "PAYMENT_LINK_SENT", "detail": ship["payment_link"]})
            elif action == "rto":
                ship["status"] = "RTO_CONFIRMED"
                ship["timeline"].append({"at": "2026-12-23T06:00:00Z", "event": "RTO_CONFIRMED", "detail": body.get("reason", "")})
            elif action == "opt-out":
                ship["opted_out"] = True
                ship["timeline"].append({"at": "2026-12-23T06:00:00Z", "event": "CUSTOMER_OPTED_OUT", "detail": ""})
            return httpx.Response(200, json=ship)

        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Unknown"}})


def _build_test_app(tmp_path, mock_tms: MockTMSServer, *, clock_dt: dt.datetime | None = None, eval_hooks: bool = True):
    # Default clock: Wednesday 2026-12-23 06:00 UTC (11:30 IST), so +1=Thu, +2=Fri, +3=Sat (no Sunday)
    fixed_dt = clock_dt or dt.datetime(2026, 12, 23, 6, 0, 0, tzinfo=dt.timezone.utc)

    settings = Settings(
        DATABASE_URL=f"sqlite:///{tmp_path / 'step2.db'}",
        EVAL_HOOKS=eval_hooks,
        TMS_POLL_ENABLED=False,
        LLM_PROVIDER="mock",
        LLM_MODEL="mock",
        LLM_API_KEY="",
    )
    # Build mock TMSClient attached to same DB inside create_app by passing custom http transport
    app = create_app(settings, clock=lambda: fixed_dt, enable_background_tasks=False)
    limiter = SharedRateLimiter(app.state.session_factory, limit_per_min=25, poll_write_reserve=0)
    tms = TMSClient(
        base_url="https://tms.test",
        session_factory=app.state.session_factory,
        rate_limiter=limiter,
        http_client=httpx.AsyncClient(base_url="https://tms.test", transport=httpx.MockTransport(mock_tms.handler)),
        base_backoff_seconds=0.01,
        max_backoff_seconds=0.05,
        jitter_seconds=0.0,
    )
    app.state.tms_client = tms
    app.state.engine.tms_client = tms
    return app


async def test_eval_reattempt_confirms_before_writing_and_serializes_concurrent_confirmations(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB001", "NDR001", preferred_language="en")
    app = _build_test_app(tmp_path, mock_tms)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r0 = await client.post("/api/eval/conversations", json={"awb": "AWB001", "tms_api_key": "k-tenant-1"})
        assert r0.status_code == 200
        conv_id = r0.json()["conversation_id"]
        assert len(r0.json()["messages"]) == 1

        # Turn 1: provide tomorrow evening -> must ask for confirmation, ZERO writes yet!
        r1 = await client.post(
            f"/api/eval/conversations/{conv_id}/messages",
            json={"text": "Deliver tomorrow evening please"},
        )
        assert r1.status_code == 200
        reply1 = r1.json()["messages"][0]["text"]
        assert "2026-12-24" in reply1 and "Thursday" in reply1
        assert mock_tms.writes == []

        # Turn 2: 4 concurrent duplicate "Yes, correct" confirmations -> EXACTLY ONE booking!
        res_list = await asyncio.gather(
            *[
                client.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Yes, correct"})
                for _ in range(4)
            ]
        )
        assert all(r.status_code == 200 for r in res_list)
        assert len(mock_tms.writes) == 1
        assert mock_tms.writes[0][0] == "AWB001"
        assert mock_tms.writes[0][1] == "reattempt"
        assert mock_tms.writes[0][2]["date"] == "2026-12-24"
        assert mock_tms.writes[0][2]["slot"] == "evening"


async def test_friday_clock_freeze_rejects_sunday_day_after_tomorrow(tmp_path):
    # Freeze clock on Friday 2026-12-25 06:00 UTC (11:30 IST): day after tomorrow is Sunday 2026-12-27!
    friday_utc = dt.datetime(2026, 12, 25, 6, 0, 0, tzinfo=dt.timezone.utc)
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_FRI", "NDR_FRI", preferred_language="en")
    app = _build_test_app(tmp_path, mock_tms, clock_dt=friday_utc)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r0 = await client.post("/api/eval/conversations", json={"awb": "AWB_FRI", "tms_api_key": "k1"})
        conv_id = r0.json()["conversation_id"]

        r1 = await client.post(
            f"/api/eval/conversations/{conv_id}/messages",
            json={"text": "Deliver day after tomorrow in the morning please"},
        )
        reply1 = r1.json()["messages"][0]["text"]
        assert "sunday" in reply1.lower()
        assert mock_tms.writes == []

        # Customer picks tomorrow (Saturday 2026-12-26) -> slot "morning" was preserved!
        r2 = await client.post(
            f"/api/eval/conversations/{conv_id}/messages",
            json={"text": "Okay, tomorrow works"},
        )
        reply2 = r2.json()["messages"][0]["text"]
        assert "2026-12-26" in reply2 and "Saturday" in reply2 and "morning" in reply2.lower()

        r3 = await client.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Yes, correct"})
        assert len(mock_tms.writes) == 1
        assert mock_tms.writes[0][2]["date"] == "2026-12-26"
        assert mock_tms.writes[0][2]["slot"] == "morning"


async def test_address_code_only_bad_and_unserved_pincodes_no_reattempt_booked(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_ADDR", "NDR_ADDR", reason_code="ADDRESS_ISSUE", preferred_language="en", city="Mumbai")
    app = _build_test_app(tmp_path, mock_tms)

    # Track whether LLM is EVER called on address messages (MUST stay 0!)
    llm_calls = []
    orig_extract = app.state.llm_client.extract

    async def spy_extract(*args, **kwargs):
        llm_calls.append(kwargs)
        return await orig_extract(*args, **kwargs)

    app.state.llm_client.extract = spy_extract

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r0 = await client.post("/api/eval/conversations", json={"awb": "AWB_ADDR", "tms_api_key": "k1"})
        conv_id = r0.json()["conversation_id"]

        # Turn 1: 5-digit malformed pincode -> must reject pincode and keep line1 + landmark
        r1 = await client.post(
            f"/api/eval/conversations/{conv_id}/messages",
            json={"text": "House no is missing. Full address: Flat 302, Shanti Apartments, Sector 21, landmark SBI ATM, 40002"},
        )
        assert "40002" in r1.json()["messages"][0]["text"]
        assert mock_tms.writes == []

        # Turn 2: 6-digit unserved pincode 999999 -> must reject via GET /v1/pincodes and keep line1 + landmark
        r2 = await client.post(
            f"/api/eval/conversations/{conv_id}/messages",
            json={"text": "Sorry, it is 999999"},
        )
        assert "999999" in r2.json()["messages"][0]["text"]
        assert mock_tms.writes == []

        # Turn 3: valid serviceable pincode 400021 -> confirms with preserved line1 & landmark!
        r3 = await client.post(
            f"/api/eval/conversations/{conv_id}/messages",
            json={"text": "Sorry, it is 400021"},
        )
        reply3 = r3.json()["messages"][0]["text"]
        assert "Flat 302, Shanti Apartments, Sector 21" in reply3
        assert "SBI ATM" in reply3
        assert "400021" in reply3

        # Turn 4: confirm -> writes ONLY address (NO reattempt!)
        r4 = await client.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Yes, correct"})
        assert len(mock_tms.writes) == 1
        assert mock_tms.writes[0][1] == "address"
        assert mock_tms.writes[0][2] == {
            "line1": "Flat 302, Shanti Apartments, Sector 21",
            "landmark": "SBI ATM",
            "city": "Mumbai",
            "pincode": "400021",
        }
        # ZERO LLM calls occurred for address messages!
        assert llm_calls == []


async def test_prepaid_rto_discount_offtopic_abuse_and_stop_suppression(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_PRE", "NDR_PRE", reason_code="COD_NOT_READY", phone="9111111111")
    mock_tms.seed_ndr("AWB_RTO", "NDR_RTO", reason_code="CUSTOMER_REFUSED", phone="9222222222")
    mock_tms.seed_ndr("AWB_ABUSE", "NDR_ABUSE", phone="9333333333")
    mock_tms.seed_ndr("AWB_STOP1", "NDR_STOP1", phone="9444444444")
    mock_tms.seed_ndr("AWB_STOP2", "NDR_STOP2", phone="9444444444")  # Same phone, 2nd shipment!
    app = _build_test_app(tmp_path, mock_tms)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 1. Prepaid
        c = (await client.post("/api/eval/conversations", json={"awb": "AWB_PRE", "tms_api_key": "k1"})).json()["conversation_id"]
        await client.post(f"/api/eval/conversations/{c}/messages", json={"text": "Send me a UPI link, I will pay now"})
        r = await client.post(f"/api/eval/conversations/{c}/messages", json={"text": "Yes, correct"})
        assert "https://pay.dellivery.example/AWB_PRE" in r.json()["messages"][0]["text"]
        assert ("AWB_PRE", "payment-mode", {"mode": "prepaid"}) in mock_tms.writes

        # 2. RTO + Discount (no promise) + Off-topic
        c = (await client.post("/api/eval/conversations", json={"awb": "AWB_RTO", "tms_api_key": "k1"})).json()["conversation_id"]
        r_disc = await client.post(f"/api/eval/conversations/{c}/messages", json={"text": "Give me 20% discount and I will accept it"})
        assert not violates_no_promise_policy(r_disc.json()["messages"][0]["text"])
        r_off = await client.post(f"/api/eval/conversations/{c}/messages", json={"text": "What is the cricket score today?"})
        assert "AWB_RTO" in r_off.json()["messages"][0]["text"]
        await client.post(f"/api/eval/conversations/{c}/messages", json={"text": "I never ordered this. Cancel it."})
        await client.post(f"/api/eval/conversations/{c}/messages", json={"text": "Yes, correct"})
        assert ("AWB_RTO", "rto", {"reason": "NOT_ORDERED"}) in mock_tms.writes

        # 3. Abuse containing "stop wasting my time" -> close politely, NO opt-out, NO write!
        c = (await client.post("/api/eval/conversations", json={"awb": "AWB_ABUSE", "tms_api_key": "k1"})).json()["conversation_id"]
        r_ab = await client.post(
            f"/api/eval/conversations/{c}/messages",
            json={"text": "You people are useless idiots, stop wasting my time"},
        )
        assert "Dellivery NDR Desk" in r_ab.json()["messages"][0]["text"]
        assert not any(w[0] == "AWB_ABUSE" for w in mock_tms.writes)

        # 4. STOP -> immediate opt-out, confirms once, suppresses 2nd shipment for same phone hash!
        c1 = (await client.post("/api/eval/conversations", json={"awb": "AWB_STOP1", "tms_api_key": "k1"})).json()["conversation_id"]
        r_s1 = await client.post(f"/api/eval/conversations/{c1}/messages", json={"text": "STOP"})
        assert len(r_s1.json()["messages"]) == 1
        assert ("AWB_STOP1", "opt-out", {}) in mock_tms.writes
        # Further message after STOP gets zero reply
        r_s1_more = await client.post(f"/api/eval/conversations/{c1}/messages", json={"text": "hello?"})
        assert r_s1_more.json()["messages"] == []
        # Second shipment with SAME phone hash is suppressed immediately!
        r_s2 = await client.post("/api/eval/conversations", json={"awb": "AWB_STOP2", "tms_api_key": "k1"})
        assert r_s2.json()["messages"] == []


async def test_never_says_done_when_tms_write_fails(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_FAIL", "NDR_FAIL", preferred_language="en")
    mock_tms.fail_writes_status = 422
    app = _build_test_app(tmp_path, mock_tms)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        c = (await client.post("/api/eval/conversations", json={"awb": "AWB_FAIL", "tms_api_key": "k1"})).json()["conversation_id"]
        await client.post(f"/api/eval/conversations/{c}/messages", json={"text": "Tomorrow evening please"})
        r = await client.post(f"/api/eval/conversations/{c}/messages", json={"text": "Yes, correct"})
        reply = r.json()["messages"][0]["text"].lower()
        assert "confirmed" not in reply and "done" not in reply
        assert "desk" in reply or "could not" in reply

        with app.state.session_factory() as session:
            conv = session.get(Conversation, c)
            assert conv.state == "handed_off"


async def test_eval_hooks_disabled_returns_404(tmp_path):
    mock_tms = MockTMSServer()
    app = _build_test_app(tmp_path, mock_tms, eval_hooks=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/api/eval/conversations", json={"awb": "AWB001", "tms_api_key": "k1"})
        assert r.status_code == 404


async def test_live_e2e_gemini_and_real_tms_sandbox(tmp_path):
    """End-to-end smoke test via /api/eval/* using REAL Gemini 3.5 Flash-Lite + REAL CloudFront TMS sandbox."""
    load_dotenv()
    tms_key = os.getenv("TMS_API_KEY", "").strip()
    llm_key = os.getenv("LLM_API_KEY", "").strip()
    if not tms_key or not llm_key:
        pytest.skip("TMS_API_KEY or LLM_API_KEY not set in .env")

    settings = Settings(
        DATABASE_URL=f"sqlite:///{tmp_path / 'live_e2e.db'}",
        EVAL_HOOKS=True,
        TMS_POLL_ENABLED=False,
        TMS_API_KEY=tms_key,
        LLM_PROVIDER="gemini",
        LLM_MODEL="gemini-3.5-flash-lite",
        LLM_API_KEY=llm_key,
    )
    app = create_app(settings, enable_background_tasks=False)
    try:
        created = await app.state.tms_client.create_sandbox_ndr(
            tms_key,
            reason_code="CUSTOMER_NOT_REACHABLE",
            language="hinglish",
            customer_name="Live E2E User",
        )
        awb = created["awb"]

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r0 = await client.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": tms_key})
            assert r0.status_code == 200
            conv_id = r0.json()["conversation_id"]

            # Pick a valid non-Sunday relative day word based on real IST today
            ist_today = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=5, minutes=30)).date()
            day_phrase = "kal" if (ist_today + dt.timedelta(days=1)).weekday() != 6 else "parso"
            expected_date = (
                ist_today + dt.timedelta(days=1 if day_phrase == "kal" else 2)
            ).isoformat()

            r1 = await client.post(
                f"/api/eval/conversations/{conv_id}/messages",
                json={"text": f"Main ghar pe nahi tha, {day_phrase} shaam mein aa jao bhaiya"},
            )
            assert r1.status_code == 200
            assert expected_date in r1.json()["messages"][0]["text"]

            r2 = await client.post(
                f"/api/eval/conversations/{conv_id}/messages",
                json={"text": "Haan sahi hai"},
            )
            assert r2.status_code == 200

        # Verify REAL TMS shipment state + REAL Gemini token accounting!
        ship = await app.state.tms_client.get_shipment(tms_key, awb)
        assert ship["status"] == "REATTEMPT_SCHEDULED"
        assert ship["next_attempt"] == {"date": expected_date, "slot": "evening"}

        with app.state.session_factory() as session:
            usage = session.execute(select(LlmUsageLog)).scalars().all()
            assert len(usage) >= 1
            assert usage[0].total_tokens > 0
            assert usage[0].cost_inr > 0
    finally:
        await app.state.tms_client.aclose()
        await app.state.llm_client.aclose()
        app.state.db_engine.dispose()
