from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.db.models import LlmUsageLog
from app.main import create_app
from app.tms.client import TMSClient
from app.tms.rate_limiter import SharedRateLimiter
from eval.run_harness import evaluate_dataset
from tests.test_state_machine_and_eval import MockTMSServer

ROOT = Path(__file__).resolve().parent.parent


def _make_ops_app(tmp_path, mock_tms: MockTMSServer):
    fixed_dt = dt.datetime(2026, 12, 23, 6, 0, 0, tzinfo=dt.timezone.utc)
    settings = Settings(
        DATABASE_URL=f"sqlite:///{tmp_path / 'step4.db'}",
        EVAL_HOOKS=True,
        TMS_POLL_ENABLED=False,
        TMS_API_KEY="demo-tenant-key",
        OPS_ADMIN_USERNAME="fatima",
        OPS_ADMIN_PASSWORD="strong-test-password",
        APP_SECRET_KEY="test-jwt-secret-key-for-step4-tests-1234",
        LLM_PROVIDER="mock",
        LLM_MODEL="mock",
        LLM_API_KEY="",
    )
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


async def test_ops_console_auth_filters_masked_pii_takeover_timeline_and_metrics(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr(
        "AWB_OPS_1",
        "NDR_OPS_1",
        reason_code="ADDRESS_ISSUE",
        brand="boAt",
        preferred_language="en",
        phone="9876543210",
        name="Kavya Sharma",
        city="Bengaluru",
    )
    mock_tms.seed_ndr(
        "AWB_OPS_2",
        "NDR_OPS_2",
        reason_code="CUSTOMER_NOT_REACHABLE",
        brand="Plum",
        preferred_language="hi",
        phone="9123456789",
        name="Rohan Gupta",
        city="Delhi",
    )
    app = _make_ops_app(tmp_path, mock_tms)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 1. Unauthenticated access to Ops API MUST return 401
        assert (await client.get("/api/ops/conversations")).status_code == 401
        assert (await client.get("/api/ops/metrics")).status_code == 401

        # 2. Bad login -> 401; Good login -> JWT
        assert (
            await client.post("/api/ops/login", json={"username": "fatima", "password": "wrong"})
        ).status_code == 401
        login_res = await client.post(
            "/api/ops/login",
            json={"username": "fatima", "password": "strong-test-password"},
        )
        assert login_res.status_code == 200
        headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}

        # 3. Run an address conversation via Customer Chat API & a second active conversation
        c1 = (await client.post("/api/chat/conversations", json={"awb": "AWB_OPS_1"})).json()["conversation_id"]
        await client.post(
            f"/api/chat/conversations/{c1}/messages",
            json={"text": "Address wrong. Flat 302, Shanti Apartments, near SBI ATM, pincode 560038"},
        )
        await client.post(f"/api/chat/conversations/{c1}/messages", json={"text": "Yes, correct"})

        c2 = (await client.post("/api/chat/conversations", json={"awb": "AWB_OPS_2"})).json()["conversation_id"]

        # Seed a mock LLM usage record to verify INR cost-per-outcome computation
        with app.state.session_factory() as session:
            session.add(
                LlmUsageLog(
                    conversation_id=c1,
                    provider="gemini",
                    model="gemini-3.5-flash-lite",
                    prompt_tokens=200,
                    completion_tokens=40,
                    total_tokens=240,
                    cost_inr=0.0125,
                    latency_ms=180,
                )
            )
            session.commit()

        # 4. Filters (status, reason, brand, language)
        all_list = (await client.get("/api/ops/conversations", headers=headers)).json()
        assert all_list["total"] == 2

        by_brand = (await client.get("/api/ops/conversations?brand=boAt&status=resolved", headers=headers)).json()
        assert by_brand["total"] == 1 and by_brand["items"][0]["awb"] == "AWB_OPS_1"

        by_lang = (await client.get("/api/ops/conversations?language=hi", headers=headers)).json()
        assert by_lang["total"] == 1 and by_lang["items"][0]["awb"] == "AWB_OPS_2"

        # 5. PII Masking check across list AND conversation detail + timeline!
        detail = (await client.get(f"/api/ops/conversations/{c1}", headers=headers)).json()
        serialized_detail = json.dumps(detail)
        assert "9876543210" not in serialized_detail
        assert "Kavya Sharma" not in serialized_detail
        assert "Shanti Apartments" not in serialized_detail
        assert detail["conversation"]["customer_phone_masked"] == "******3210"
        assert detail["conversation"]["customer_name_masked"] == "K**** S****"
        assert len(detail["timeline"]) >= 2
        assert len(detail["outbox"]) == 1
        assert len(detail["tms_timeline"]) >= 1

        # 6. Human takeover & desk reply -> silences automated agent, visible in customer chat!
        tk = await client.post(f"/api/ops/conversations/{c2}/takeover", headers=headers)
        assert tk.status_code == 200 and tk.json()["taken_over_by"] == "fatima"

        rep = await client.post(
            f"/api/ops/conversations/{c2}/reply",
            headers=headers,
            json={"text": "Hi, this is Fatima from Dellivery NDR desk."},
        )
        assert rep.status_code == 200

        # Customer sends message -> agent MUST stay silent!
        cust_msg = (
            await client.post(f"/api/chat/conversations/{c2}/messages", json={"text": "Tomorrow morning"})
        ).json()
        assert cust_msg["new_messages"] == []
        assert any(m["sender"] == "human_desk" for m in cust_msg["messages"])

        # 7. Metrics: contacted, resolved, outcome_captured_pct (NOT rescued!), median resolve time, INR cost
        m = (await client.get("/api/ops/metrics", headers=headers)).json()
        assert m["contacted"] == 2
        assert m["resolved"] == 1
        assert m["outcome_captured_pct"] == 50.0
        assert m["cost_per_outcome_inr"] == 0.0125
        assert m["median_time_to_resolve_minutes"] is not None
        assert "not" in m["note"].lower() and "rescued" in m["note"].lower()

        # 8. Brands endpoint returns all 10 seeded brands
        brands_res = (await client.get("/api/ops/brands", headers=headers)).json()
        assert len(brands_res["brands"]) == 10

        # 9. Built React SPA is served on the same FastAPI server
        spa_root = await client.get("/")
        assert spa_root.status_code == 200 and "Dellivery NDR Rescue" in spa_root.text
        spa_ops = await client.get("/ops")
        assert spa_ops.status_code == 200 and "Dellivery NDR Rescue" in spa_ops.text


async def test_eval_harness_300_samples_and_40_unique_paraphrases():
    samples_path = ROOT / "pack" / "sample_conversations.jsonl"
    para_path = ROOT / "eval" / "paraphrases_40.jsonl"
    assert para_path.exists()

    paras = [json.loads(line) for line in para_path.open(encoding="utf-8") if line.strip()]
    assert len(paras) == 40
    # Verify 10 paraphrases per language
    for lang in ("en", "hinglish", "hi", "ta"):
        assert sum(1 for p in paras if p["language"] == lang) == 10

    if samples_path.exists():
        samples = [json.loads(line) for line in samples_path.open(encoding="utf-8") if line.strip()]
        assert len(samples) == 300
        # Verify zero copied customer turns between 40 paraphrases and 300 samples
        sample_turns = {t.strip().lower() for s in samples for t in s["customer_turns"] if len(t.strip()) > 15}
        for p in paras:
            for t in p["customer_turns"]:
                if len(t.strip()) > 15:
                    assert t.strip().lower() not in sample_turns, f"Paraphrase copied from samples: {t}"

        r_samples = await evaluate_dataset(samples, mode="offline")
        assert r_samples["overall"]["action_pct"] >= 99.0
        assert r_samples["overall"]["fields_pct"] >= 99.0
        assert r_samples["overall"]["script_pct"] >= 99.0

    r_para = await evaluate_dataset(paras, mode="offline")
    assert r_para["overall"]["action_pct"] >= 95.0
    assert r_para["overall"]["fields_pct"] >= 95.0
    assert r_para["overall"]["script_pct"] >= 95.0
