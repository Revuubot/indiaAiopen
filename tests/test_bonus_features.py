from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.tms.client import TMSClient
from app.tms.rate_limiter import SharedRateLimiter
from tests.test_state_machine_and_eval import MockTMSServer


def _make_bonus_app(tmp_path, mock_tms: MockTMSServer, **flag_overrides):
    fixed_dt = dt.datetime(2026, 12, 23, 6, 0, 0, tzinfo=dt.timezone.utc)
    defaults = dict(
        DATABASE_URL=f"sqlite:///{tmp_path / 'bonus.db'}",
        EVAL_HOOKS=True,
        TMS_POLL_ENABLED=False,
        TMS_API_KEY="demo-tenant-key",
        OPS_ADMIN_USERNAME="fatima",
        OPS_ADMIN_PASSWORD="bonus-password",
        APP_SECRET_KEY="bonus-test-jwt-secret-key-32-chars!!",
        LLM_PROVIDER="mock",
        LLM_MODEL="mock",
        LLM_API_KEY="",
        FEATURE_DECISION_TRAIL=False,
        FEATURE_FAILURE_DEMO=False,
        FEATURE_QUICK_REPLIES=False,
        FEATURE_HANDOFF_CARD=False,
        FEATURE_VOICE_FOLLOWUP=False,
        FEATURE_BRAND_SETTINGS=False,
    )
    defaults.update(flag_overrides)
    app = create_app(Settings(**defaults), clock=lambda: fixed_dt, enable_background_tasks=False)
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


async def _ops_headers(client: httpx.AsyncClient) -> dict[str, str]:
    r = await client.post("/api/ops/login", json={"username": "fatima", "password": "bonus-password"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


# === BONUS #1: Decision Trail ("Why this write?") ===

async def test_bonus1_decision_trail_flag_gating_and_masked_audit(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_DT1", "NDR_DT1", reason_code="ADDRESS_ISSUE", phone="9876543210", name="Priya Nair")
    mock_tms.seed_ndr("AWB_DT2", "NDR_DT2", reason_code="CUSTOMER_NOT_REACHABLE", phone="9111222333")

    # 1. Flag OFF -> endpoint returns 404
    (tmp_path / "off").mkdir(exist_ok=True)
    app_off = _make_bonus_app(tmp_path / "off", mock_tms, FEATURE_DECISION_TRAIL=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_off), base_url="http://test") as client:
        hdrs = await _ops_headers(client)
        cid = (await client.post("/api/chat/conversations", json={"awb": "AWB_DT1"})).json()["conversation_id"]
        assert (await client.get(f"/api/ops/conversations/{cid}/decision-trail", headers=hdrs)).status_code == 404

    # 2. Flag ON -> full decision trail with masked PII, intent, validations, confirmation, idempotency_key, attempts, TMS response
    (tmp_path / "on").mkdir(exist_ok=True)
    app_on = _make_bonus_app(tmp_path / "on", mock_tms, FEATURE_DECISION_TRAIL=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_on), base_url="http://test") as client:
        hdrs = await _ops_headers(client)
        cid = (await client.post("/api/chat/conversations", json={"awb": "AWB_DT1"})).json()["conversation_id"]
        await client.post(
            f"/api/chat/conversations/{cid}/messages",
            json={"text": "Address wrong. Flat 302, Shanti Apartments, near SBI ATM, pincode 560038"},
        )
        await client.post(f"/api/chat/conversations/{cid}/messages", json={"text": "Yes, correct"})

        trail_res = await client.get(f"/api/ops/conversations/{cid}/decision-trail", headers=hdrs)
        assert trail_res.status_code == 200
        data = trail_res.json()
        assert len(data["writes"]) == 1
        w = data["writes"][0]
        assert w["action"] == "address"
        assert w["extracted_intent"]["intent"] == "address_update"
        assert w["extracted_intent"]["parsed_in_code"] is True
        assert "parsed_in_code_no_llm" in w["validations"]
        assert "pincode_serviceable:560038" in w["validations"]
        assert w["confirmation"] == "explicit_yes"
        assert len(w["idempotency_key"]) == 64
        assert w["attempts"] == 1
        assert w["tms_response"]["status_code"] == 200
        # Zero PII leaked in decision trail!
        raw_json = json.dumps(data)
        assert "Shanti Apartments" not in raw_json
        assert "9876543210" not in raw_json
        assert "Priya Nair" not in raw_json

        # Also test opt-out trail
        cid2 = (await client.post("/api/chat/conversations", json={"awb": "AWB_DT2"})).json()["conversation_id"]
        await client.post(f"/api/chat/conversations/{cid2}/messages", json={"text": "STOP"})
        t2 = (await client.get(f"/api/ops/conversations/{cid2}/decision-trail", headers=hdrs)).json()
        assert len(t2["writes"]) == 1
        assert t2["writes"][0]["action"] == "opt_out"
        assert t2["writes"][0]["confirmation"] == "immediate_opt_out_no_confirmation_required"


# === BONUS #2: Failure Demo Panel (Demo Tenant Only) ===

async def test_bonus2_failure_demo_panel_lost_response_500_429(tmp_path):
    mock_tms = MockTMSServer()

    # 1. Flag OFF -> 404
    (tmp_path / "off").mkdir(exist_ok=True)
    app_off = _make_bonus_app(tmp_path / "off", mock_tms, FEATURE_FAILURE_DEMO=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_off), base_url="http://test") as client:
        hdrs = await _ops_headers(client)
        r = await client.post("/api/ops/failure-demo", headers=hdrs, json={"fault_type": "lost_response"})
        assert r.status_code == 404

    # 2. Flag ON -> all 3 faults prove exactly 1 booking exists on TMS
    (tmp_path / "on").mkdir(exist_ok=True)
    app_on = _make_bonus_app(tmp_path / "on", mock_tms, FEATURE_FAILURE_DEMO=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_on), base_url="http://test") as client:
        hdrs = await _ops_headers(client)

        r_lost = await client.post("/api/ops/failure-demo", headers=hdrs, json={"fault_type": "lost_response"})
        assert r_lost.status_code == 200
        d_lost = r_lost.json()
        assert d_lost["write_ok"] is True
        assert d_lost["verified_via_timeline"] is True
        assert d_lost["tms_bookings_count"] == 1
        assert d_lost["exactly_one_booking"] is True

        r_500 = await client.post("/api/ops/failure-demo", headers=hdrs, json={"fault_type": "http_500"})
        assert r_500.status_code == 200
        d_500 = r_500.json()
        assert d_500["write_ok"] is True and d_500["attempts"] == 2
        assert d_500["tms_bookings_count"] == 1 and d_500["exactly_one_booking"] is True

        r_429 = await client.post("/api/ops/failure-demo", headers=hdrs, json={"fault_type": "http_429"})
        assert r_429.status_code == 200
        d_429 = r_429.json()
        assert d_429["write_ok"] is True and d_429["attempts"] == 2
        assert d_429["tms_bookings_count"] == 1 and d_429["exactly_one_booking"] is True


# === BONUS #3: Quick-Reply Chips (Valid Dates/Slots, No Sunday, Typed Still Works, Eval Plain Text) ===

async def test_bonus3_quick_reply_chips_friday_no_sunday_and_eval_plain_text(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_QR1", "NDR_QR1", reason_code="CUSTOMER_NOT_REACHABLE", preferred_language="en")
    mock_tms.seed_ndr("AWB_QR2", "NDR_QR2", reason_code="CUSTOMER_NOT_REACHABLE", preferred_language="en")

    # 1. Flag OFF -> quick_replies is empty
    (tmp_path / "off").mkdir(exist_ok=True)
    app_off = _make_bonus_app(tmp_path / "off", mock_tms, FEATURE_QUICK_REPLIES=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_off), base_url="http://test") as client:
        r0 = (await client.post("/api/chat/conversations", json={"awb": "AWB_QR1"})).json()
        assert r0["quick_replies"] == []

    # 2. Flag ON on Friday 2026-12-25 IST (Sunday = 2026-12-27 MUST NOT appear!)
    (tmp_path / "on").mkdir(exist_ok=True)
    app_on = _make_bonus_app(tmp_path / "on", mock_tms, FEATURE_QUICK_REPLIES=True)
    friday_utc = dt.datetime(2026, 12, 25, 6, 0, 0, tzinfo=dt.timezone.utc)
    app_on.state.engine._clock = lambda: friday_utc

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_on), base_url="http://test") as client:
        r0 = (await client.post("/api/chat/conversations", json={"awb": "AWB_QR1"})).json()
        chips = r0["quick_replies"]
        labels = [c["label"] for c in chips]
        values = [c["value"] for c in chips]
        # Sunday 2026-12-27 must NOT be offered!
        assert not any("2026-12-27" in v or "Sun" in l for l, v in zip(labels, values))
        assert any("2026-12-26" in v for v in values)
        assert {"Morning", "Afternoon", "Evening"}.issubset(set(labels))
        assert "Talk to a person" in labels

        # Click a date chip, then TYPE a slot (mixed chip + typed replies both work!)
        cid = r0["conversation_id"]
        sat_chip = next(c for c in chips if "2026-12-26" in c["value"])
        r1 = (await client.post(f"/api/chat/conversations/{cid}/messages", json={"text": sat_chip["value"]})).json()
        assert r1["state"] == "collecting"

        r2 = (await client.post(f"/api/chat/conversations/{cid}/messages", json={"text": "evening works"})).json()
        assert r2["state"] == "awaiting_confirmation"
        confirm_labels = [c["label"] for c in r2["quick_replies"]]
        assert confirm_labels == ["Yes", "Change", "Talk to a person"]

        # Click Yes chip -> resolves & clears chips
        r3 = (await client.post(f"/api/chat/conversations/{cid}/messages", json={"text": r2["quick_replies"][0]["value"]})).json()
        assert r3["state"] == "resolved"
        assert r3["quick_replies"] == []

        # Eval hook with EVAL_HOOKS=1 & FEATURE_QUICK_REPLIES=1 MUST stay plain text (no quick_replies key!)
        ev = (await client.post("/api/eval/conversations", json={"awb": "AWB_QR2", "tms_api_key": "demo-tenant-key"})).json()
        assert "quick_replies" not in ev
        assert set(ev.keys()) == {"conversation_id", "messages"}
        assert set(ev["messages"][0].keys()) == {"text"}


# === BONUS #4: Desk Handoff Card (From Stored State, Zero LLM Calls) ===

async def test_bonus4_desk_handoff_card_from_stored_state_zero_llm_calls(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_HO1", "NDR_HO1", reason_code="ADDRESS_ISSUE", phone="9876543210", name="Meera Iyer")
    mock_tms.seed_ndr("AWB_HO2", "NDR_HO2", reason_code="CUSTOMER_NOT_REACHABLE", preferred_language="hi")

    # 1. Flag OFF -> 404
    (tmp_path / "off").mkdir(exist_ok=True)
    app_off = _make_bonus_app(tmp_path / "off", mock_tms, FEATURE_HANDOFF_CARD=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_off), base_url="http://test") as client:
        hdrs = await _ops_headers(client)
        cid = (await client.post("/api/chat/conversations", json={"awb": "AWB_HO1"})).json()["conversation_id"]
        assert (await client.get(f"/api/ops/conversations/{cid}/handoff-card", headers=hdrs)).status_code == 404

    # 2. Flag ON -> built purely from stored state with ZERO LLM calls and zero raw PII
    (tmp_path / "on").mkdir(exist_ok=True)
    app_on = _make_bonus_app(tmp_path / "on", mock_tms, FEATURE_HANDOFF_CARD=True)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_on), base_url="http://test") as client:
        hdrs = await _ops_headers(client)

        # Case A: Partial address (bad 5-digit pincode) then customer asks for human
        cid1 = (await client.post("/api/chat/conversations", json={"awb": "AWB_HO1"})).json()["conversation_id"]
        await client.post(
            f"/api/chat/conversations/{cid1}/messages",
            json={"text": "Flat 302, Shanti Apartments, near SBI ATM, pincode 40002"},
        )
        await client.post(f"/api/chat/conversations/{cid1}/messages", json={"text": "Talk to a person"})

        # Spy on LLM extract while fetching handoff card -> MUST be 0 calls!
        card_llm_calls = []
        orig_extract = app_on.state.llm_client.extract

        async def spy(*args, **kwargs):
            card_llm_calls.append(1)
            return await orig_extract(*args, **kwargs)

        app_on.state.llm_client.extract = spy
        card1_res = await client.get(f"/api/ops/conversations/{cid1}/handoff-card", headers=hdrs)
        assert card1_res.status_code == 200
        assert card_llm_calls == []
        c1 = card1_res.json()
        assert c1["reason"] == "ADDRESS_ISSUE"
        assert c1["collected"]["landmark"] == "SBI ATM"
        assert "valid_serviceable_6_digit_pincode" in c1["missing"]
        assert "human" in c1["why_handed_off"].lower()
        assert c1["suggested_next_step"]
        assert c1["built_from_stored_state"] is True and c1["llm_called"] is False
        # Zero raw PII leaked
        assert "Shanti Apartments" not in json.dumps(c1)
        assert "9876543210" not in json.dumps(c1)

        # Case B: No-reply after 30m reminder -> handoff card reflects no_reply_after_reminder
        cid2 = (await client.post("/api/chat/conversations", json={"awb": "AWB_HO2"})).json()["conversation_id"]
        base_now = dt.datetime(2026, 12, 23, 6, 0, 0, tzinfo=dt.timezone.utc)
        app_on.state.engine._clock = lambda: base_now + dt.timedelta(minutes=31)
        app_on.state.engine.process_due_reminders(30)
        app_on.state.engine._clock = lambda: base_now + dt.timedelta(minutes=62)
        app_on.state.engine.process_due_reminders(30)

        c2 = (await client.get(f"/api/ops/conversations/{cid2}/handoff-card", headers=hdrs)).json()
        assert card_llm_calls == []
        assert "customer_response" in c2["missing"]
        assert "reminder" in c2["why_handed_off"].lower()
        assert "Hindi" in c2["suggested_next_step"]


# === BONUS #6: Brand Settings Screen (Edit Tone, Allowed Actions, Languages, Voice + Live Preview) ===

async def test_bonus6_brand_settings_edit_preview_and_live_enforcement(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_BS1", "NDR_BS1", brand="Wakefit", reason_code="COD_NOT_READY", preferred_language="en")

    # 1. Flag OFF -> PUT & preview return 404
    (tmp_path / "off").mkdir(exist_ok=True)
    app_off = _make_bonus_app(tmp_path / "off", mock_tms, FEATURE_BRAND_SETTINGS=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_off), base_url="http://test") as client:
        hdrs = await _ops_headers(client)
        assert (
            await client.put(
                "/api/ops/brands/Wakefit",
                headers=hdrs,
                json={"tone": "formal", "allowed_actions": ["reattempt"], "languages": ["en"], "voice_enabled": False},
            )
        ).status_code == 404
        assert (
            await client.post(
                "/api/ops/brands/preview",
                headers=hdrs,
                json={"brand": "Wakefit", "tone": "formal", "preferred_language": "en"},
            )
        ).status_code == 404

    # 2. Flag ON -> preview across scripts, persist edits, verify immediate runtime enforcement
    (tmp_path / "on").mkdir(exist_ok=True)
    app_on = _make_bonus_app(tmp_path / "on", mock_tms, FEATURE_BRAND_SETTINGS=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_on), base_url="http://test") as client:
        hdrs = await _ops_headers(client)

        p_en = (
            await client.post(
                "/api/ops/brands/preview",
                headers=hdrs,
                json={"brand": "Wakefit", "tone": "formal", "preferred_language": "en", "reason_code": "COD_NOT_READY"},
            )
        ).json()
        assert p_en["opening_preview"].startswith("Dear customer!")

        p_hi = (
            await client.post(
                "/api/ops/brands/preview",
                headers=hdrs,
                json={"brand": "Wakefit", "tone": "formal", "preferred_language": "hi", "reason_code": "ADDRESS_ISSUE"},
            )
        ).json()
        assert "नमस्कार" in p_hi["opening_preview"]

        p_ta = (
            await client.post(
                "/api/ops/brands/preview",
                headers=hdrs,
                json={"brand": "Wakefit", "tone": "friendly", "preferred_language": "ta", "reason_code": "ADDRESS_ISSUE"},
            )
        ).json()
        assert "வணக்கம்" in p_ta["opening_preview"]

        # Update Wakefit -> formal tone, disable prepaid, toggle voice_enabled=True (remains inactive under EVAL_HOOKS=1!)
        upd = await client.put(
            "/api/ops/brands/Wakefit",
            headers=hdrs,
            json={
                "tone": "formal",
                "allowed_actions": ["reattempt", "address_update", "rto"],
                "languages": ["en", "hi", "hinglish", "ta"],
                "voice_enabled": True,
            },
        )
        assert upd.status_code == 200
        u = upd.json()
        assert u["tone"] == "formal"
        assert "prepaid" not in u["allowed_actions"]
        assert u["voice_enabled"] is True
        assert u["effective_voice_active"] is False  # EVAL_HOOKS=1 forces voice OFF

        # Live conversation for Wakefit immediately uses formal greeting & blocks prepaid!
        opened = (await client.post("/api/chat/conversations", json={"awb": "AWB_BS1"})).json()
        assert opened["messages"][0]["text"].startswith("Dear customer!")
        cid = opened["conversation_id"]
        reply = (await client.post(f"/api/chat/conversations/{cid}/messages", json={"text": "Send me a UPI link"})).json()
        assert "not enabled" in reply["new_messages"][0]["text"].lower()
        assert mock_tms.writes == []




