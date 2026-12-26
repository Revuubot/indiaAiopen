from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.agent.address_parser import parse_address_in_code
from app.agent.guardrails import enforce_outgoing_guardrail, violates_no_promise_policy
from app.agent.stop_detector import is_opt_out_message
from app.agent.templates import render_no_promise
from app.config import Settings
from app.db.models import BrandConfig, Conversation, Message
from app.llm.client import LLMClient
from app.main import create_app
from app.tms.client import TMSClient
from app.tms.rate_limiter import SharedRateLimiter
from tests.test_state_machine_and_eval import MockTMSServer

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")


class MutableClock:
    def __init__(self, start: dt.datetime) -> None:
        self.now = start

    def __call__(self) -> dt.datetime:
        return self.now

    def advance_minutes(self, mins: int) -> None:
        self.now = self.now + dt.timedelta(minutes=mins)


def _make_app(tmp_path, mock_tms: MockTMSServer, *, clock: MutableClock | None = None, llm_client: LLMClient | None = None):
    clk = clock or MutableClock(dt.datetime(2026, 12, 23, 6, 0, 0, tzinfo=dt.timezone.utc))
    settings = Settings(
        DATABASE_URL=f"sqlite:///{tmp_path / 'step3.db'}",
        EVAL_HOOKS=True,
        TMS_POLL_ENABLED=False,
        LLM_PROVIDER="mock",
        LLM_MODEL="mock",
        LLM_API_KEY="",
    )
    app = create_app(settings, llm_client=llm_client, clock=clk, enable_background_tasks=False)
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
    return app, clk


# === 1. Language & Script Matching (en, hi Devanagari, hinglish Roman, ta Tamil, null bilingual) ===

async def test_opening_bilingual_when_preferred_language_null_and_script_matching(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_NULL", "NDR_NULL", preferred_language=None)
    mock_tms.seed_ndr("AWB_HI", "NDR_HI", preferred_language="hi")
    mock_tms.seed_ndr("AWB_TA", "NDR_TA", preferred_language="ta")
    mock_tms.seed_ndr("AWB_HING", "NDR_HING", preferred_language=None)
    app, _ = _make_app(tmp_path, mock_tms)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 1. preferred_language=None -> Hinglish + English bilingual opening
        r_null = await client.post("/api/eval/conversations", json={"awb": "AWB_NULL", "tms_api_key": "k1"})
        opening = r_null.json()["messages"][0]["text"]
        assert "Namaste" in opening and "Hi!" in opening

        # 2. Hindi Devanagari end-to-end -> replies MUST be Devanagari
        r_hi0 = await client.post("/api/eval/conversations", json={"awb": "AWB_HI", "tms_api_key": "k1"})
        assert _DEVANAGARI_RE.search(r_hi0.json()["messages"][0]["text"])
        cid_hi = r_hi0.json()["conversation_id"]
        r_hi1 = await client.post(
            f"/api/eval/conversations/{cid_hi}/messages",
            json={"text": "हाँ चाहिए, परसों शाम में आ जाइए।"},
        )
        msg_hi1 = r_hi1.json()["messages"][0]["text"]
        assert _DEVANAGARI_RE.search(msg_hi1) and "2026-12-25" in msg_hi1
        r_hi2 = await client.post(f"/api/eval/conversations/{cid_hi}/messages", json={"text": "हाँ, सही है"})
        assert _DEVANAGARI_RE.search(r_hi2.json()["messages"][0]["text"])

        # 3. Tamil script end-to-end -> replies MUST be Tamil script
        r_ta0 = await client.post("/api/eval/conversations", json={"awb": "AWB_TA", "tms_api_key": "k1"})
        assert _TAMIL_RE.search(r_ta0.json()["messages"][0]["text"])
        cid_ta = r_ta0.json()["conversation_id"]
        r_ta1 = await client.post(
            f"/api/eval/conversations/{cid_ta}/messages",
            json={"text": "ஆம் வேண்டும். நாளை மறுநாள் மாலை வாருங்கள்."},
        )
        msg_ta1 = r_ta1.json()["messages"][0]["text"]
        assert _TAMIL_RE.search(msg_ta1) and "2026-12-25" in msg_ta1
        r_ta2 = await client.post(f"/api/eval/conversations/{cid_ta}/messages", json={"text": "ஆம், சரி"})
        assert _TAMIL_RE.search(r_ta2.json()["messages"][0]["text"])

        # 4. Hinglish reply on null-language shipment -> replies in Roman Hinglish (no Devanagari/Tamil)
        r_hg0 = await client.post("/api/eval/conversations", json={"awb": "AWB_HING", "tms_api_key": "k1"})
        cid_hg = r_hg0.json()["conversation_id"]
        r_hg1 = await client.post(
            f"/api/eval/conversations/{cid_hg}/messages",
            json={"text": "Main ghar pe nahi tha, parso subah theek hai"},
        )
        msg_hg1 = r_hg1.json()["messages"][0]["text"]
        assert not _DEVANAGARI_RE.search(msg_hg1) and not _TAMIL_RE.search(msg_hg1)
        assert "Confirm karein" in msg_hg1 and "2026-12-25" in msg_hg1


async def test_address_parsing_and_replies_in_hindi_and_tamil_scripts(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_ADDR_HI", "NDR_ADDR_HI", reason_code="ADDRESS_ISSUE", preferred_language="hi", city="Patna")
    mock_tms.seed_ndr("AWB_ADDR_TA", "NDR_ADDR_TA", reason_code="ADDRESS_ISSUE", preferred_language="ta", city="Coimbatore")
    app, _ = _make_app(tmp_path, mock_tms)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Hindi with 5-digit bad pincode then correction
        cid_hi = (await client.post("/api/eval/conversations", json={"awb": "AWB_ADDR_HI", "tms_api_key": "k1"})).json()["conversation_id"]
        r1 = await client.post(
            f"/api/eval/conversations/{cid_hi}/messages",
            json={"text": "पता गलत है। Plot 9, Lane 4, Shivaji Colony, Government school के पास, पिनकोड 80001"},
        )
        assert _DEVANAGARI_RE.search(r1.json()["messages"][0]["text"]) and "80001" in r1.json()["messages"][0]["text"]
        r2 = await client.post(f"/api/eval/conversations/{cid_hi}/messages", json={"text": "माफ़ कीजिए, 800012 है"})
        assert _DEVANAGARI_RE.search(r2.json()["messages"][0]["text"]) and "800012" in r2.json()["messages"][0]["text"]
        await client.post(f"/api/eval/conversations/{cid_hi}/messages", json={"text": "हाँ, सही है"})
        assert ("AWB_ADDR_HI", "address", {
            "line1": "Plot 9, Lane 4, Shivaji Colony",
            "landmark": "Government school",
            "city": "Patna",
            "pincode": "800012",
        }) in mock_tms.writes

        # Tamil with 5-digit bad pincode then correction
        cid_ta = (await client.post("/api/eval/conversations", json={"awb": "AWB_ADDR_TA", "tms_api_key": "k1"})).json()["conversation_id"]
        r1 = await client.post(
            f"/api/eval/conversations/{cid_ta}/messages",
            json={"text": "முகவரி தவறு. Plot 9, Lane 4, Shivaji Colony, Government school அருகில், பின்கோடு 64101"},
        )
        assert _TAMIL_RE.search(r1.json()["messages"][0]["text"]) and "64101" in r1.json()["messages"][0]["text"]
        r2 = await client.post(f"/api/eval/conversations/{cid_ta}/messages", json={"text": "மன்னிக்கவும், 641012"})
        assert _TAMIL_RE.search(r2.json()["messages"][0]["text"]) and "641012" in r2.json()["messages"][0]["text"]
        await client.post(f"/api/eval/conversations/{cid_ta}/messages", json={"text": "ஆம், சரி"})
        assert ("AWB_ADDR_TA", "address", {
            "line1": "Plot 9, Lane 4, Shivaji Colony",
            "landmark": "Government school",
            "city": "Coimbatore",
            "pincode": "641012",
        }) in mock_tms.writes


# === 2. Later Corrections Replace Old Values ===

async def test_later_corrections_replace_old_address_and_reattempt_values(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_CORR_A", "NDR_CORR_A", reason_code="ADDRESS_ISSUE", city="Bengaluru")
    mock_tms.seed_ndr("AWB_CORR_R", "NDR_CORR_R", reason_code="CUSTOMER_NOT_REACHABLE")
    app, _ = _make_app(tmp_path, mock_tms)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Address later correction: replace landmark, then replace line1
        cid = (await client.post("/api/eval/conversations", json={"awb": "AWB_CORR_A", "tms_api_key": "k1"})).json()["conversation_id"]
        await client.post(
            f"/api/eval/conversations/{cid}/messages",
            json={"text": "Flat 302, Shanti Apartments, near SBI ATM, pincode 560038"},
        )
        await client.post(
            f"/api/eval/conversations/{cid}/messages",
            json={"text": "Actually the landmark is HDFC Bank"},
        )
        await client.post(
            f"/api/eval/conversations/{cid}/messages",
            json={"text": "Actually change address to Flat 405, Rose Residency"},
        )
        await client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Yes, correct"})
        assert ("AWB_CORR_A", "address", {
            "line1": "Flat 405, Rose Residency",
            "landmark": "HDFC Bank",
            "city": "Bengaluru",
            "pincode": "560038",
        }) in mock_tms.writes

        # Reattempt later correction: replace slot while keeping date
        cid2 = (await client.post("/api/eval/conversations", json={"awb": "AWB_CORR_R", "tms_api_key": "k1"})).json()["conversation_id"]
        await client.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "Deliver tomorrow morning"})
        r_upd = await client.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "Actually make it evening"})
        assert "2026-12-24" in r_upd.json()["messages"][0]["text"] and "evening" in r_upd.json()["messages"][0]["text"].lower()
        await client.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "Yes, correct"})
        assert ("AWB_CORR_R", "reattempt", {
            "date": "2026-12-24",
            "slot": "evening",
            "note": "Confirmed by customer via chat",
        }) in mock_tms.writes


# === 3. Mandatory Outgoing LLM Payload PII Inspection Test (PROMPT.md Safety) ===

async def test_every_outgoing_llm_payload_contains_zero_pii_or_secrets(tmp_path):
    """Captures EVERY outgoing HTTP payload sent to the LLM across all intents & verifies zero PII/keys."""
    captured_payloads: list[dict[str, Any]] = []

    def fake_gemini_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        # Return valid strict JSON classification
        user_txt = body["contents"][0]["parts"][0]["text"]
        if "tomorrow" in user_txt.lower():
            resp_json = {"intent": "reattempt", "day_word": "tomorrow", "slot": "evening", "language": "en", "rto_reason": None}
        elif "upi" in user_txt.lower():
            resp_json = {"intent": "prepaid", "day_word": None, "slot": None, "language": "en", "rto_reason": None}
        elif "cancel" in user_txt.lower():
            resp_json = {"intent": "rto", "day_word": None, "slot": None, "language": "en", "rto_reason": "not_ordered"}
        elif "discount" in user_txt.lower():
            resp_json = {"intent": "discount_or_refund", "day_word": None, "slot": None, "language": "en", "rto_reason": None}
        else:
            resp_json = {"intent": "off_topic", "day_word": None, "slot": None, "language": "en", "rto_reason": None}
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": json.dumps(resp_json)}]}}],
                "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 20, "totalTokenCount": 70},
            },
        )

    secret_tms_key = "tms_super_secret_key_987654321"
    secret_llm_key = "AIzaSyFakeSecretLlmKeyForTest1234567"
    cust_phone = "9876543210"
    cust_name = "Priyanka Subramanian"

    mock_tms = MockTMSServer()
    mock_tms.seed_ndr(
        "AWB_PII",
        "NDR_PII",
        reason_code="ADDRESS_ISSUE",
        phone=cust_phone,
        name=cust_name,
        city="Bengaluru",
        pincode="560038",
    )

    llm = LLMClient(
        provider="gemini",
        model="gemini-3.5-flash-lite",
        api_key=secret_llm_key,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake_gemini_handler)),
    )
    app, _ = _make_app(tmp_path, mock_tms, llm_client=llm)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        cid = (await client.post("/api/eval/conversations", json={"awb": "AWB_PII", "tms_api_key": secret_tms_key})).json()["conversation_id"]

        # Send address message (MUST NOT hit LLM at all!)
        before_addr = len(captured_payloads)
        await client.post(
            f"/api/eval/conversations/{cid}/messages",
            json={"text": "Address wrong. Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 560038"},
        )
        assert len(captured_payloads) == before_addr  # ZERO LLM calls for address!

        # Send non-address messages INCLUDING a customer-volunteered phone number!
        await client.post(
            f"/api/eval/conversations/{cid}/messages",
            json={"text": "Call me on +91 98765-43210 and deliver tomorrow evening"},
        )
        await client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Send UPI link"})
        await client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Give me 20% discount"})

    assert len(captured_payloads) >= 3
    forbidden_substrings = [
        cust_phone,
        "98765-43210",
        "98765 43210",
        "Priyanka",
        "Subramanian",
        "Shanti Apartments",
        "Flat 302",
        "SBI ATM",
        "560038",
        secret_tms_key,
        secret_llm_key,
    ]
    for payload in captured_payloads:
        serialized = json.dumps(payload, ensure_ascii=False)
        for bad in forbidden_substrings:
            assert bad not in serialized, f"PII/secret leak detected in LLM payload: {bad}"


# === 4. STOP vs Abuse Matrix Across All 4 Languages & Cross-Shipment Phone Hash Suppression ===

@pytest.mark.parametrize(
    "text",
    [
        "STOP",
        "stop",
        "Stop.",
        "STOP!",
        "stop bhejna band karo",
        "message bhejna band karo",
        "unsubscribe",
        "opt out",
        "स्टॉप",
        "मैसेज भेजना बंद करो",
        "संदेश भेजना बंद कीजिए",
        "मैसेज मत भेजो",
        "நிறுத்து",
        "நிறுத்துங்கள்",
        "மெசேஜ் அனுப்புவதை நிறுத்துங்கள்",
        "செய்தி அனுப்பாதீர்கள்",
        "மெசேஜ் வேண்டாம்",
    ],
)
def test_stop_detector_matches_all_multilingual_opt_outs(text: str):
    assert is_opt_out_message(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "You people are useless idiots, stop wasting my time",
        "This is the worst company, go to hell",
        "Pagal ho kya, baar baar message kyun",
        "Tum log bekaar ho, dimaag mat khao",
        "तुम लोग बेकार हो, परेशान मत करो।",
        "நீங்கள் பயனற்றவர்கள், தொல்லை செய்யாதீர்கள்.",
        "Deliver tomorrow evening please",
    ],
)
def test_stop_detector_excludes_abuse_and_normal_messages(text: str):
    assert is_opt_out_message(text) is False


async def test_stop_suppresses_formatted_phone_across_shipments_but_isolates_tenants(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_S1", "NDR_S1", phone="9444444444")
    mock_tms.seed_ndr("AWB_S2", "NDR_S2", phone="+91 94444-44444")  # Same phone, different formatting!
    app, _ = _make_app(tmp_path, mock_tms)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        c1 = (await client.post("/api/eval/conversations", json={"awb": "AWB_S1", "tms_api_key": "tenant-A"})).json()["conversation_id"]
        r_stop = await client.post(f"/api/eval/conversations/{c1}/messages", json={"text": "stop bhejna band karo"})
        assert len(r_stop.json()["messages"]) == 1
        assert ("AWB_S1", "opt-out", {}) in mock_tms.writes

        # Same tenant, second shipment -> suppressed (zero messages!)
        r_same_tenant = await client.post("/api/eval/conversations", json={"awb": "AWB_S2", "tms_api_key": "tenant-A"})
        assert r_same_tenant.json()["messages"] == []

        # Different tenant -> isolated, still opens normally!
        r_other_tenant = await client.post("/api/eval/conversations", json={"awb": "AWB_S2", "tms_api_key": "tenant-B"})
        assert len(r_other_tenant.json()["messages"]) == 1


# === 5. Outgoing Anti-Promise Guardrail ===

def test_outgoing_guardrail_blocks_promises_but_allows_refusal_templates():
    for lang in ("en", "hinglish", "hi", "ta"):
        assert not violates_no_promise_policy(render_no_promise(lang))

    bad_examples = [
        "We can give you a 20% discount if you accept today.",
        "Your refund has been approved.",
        "Free delivery is applied for you!",
        "Hum 15% discount de denge.",
        "हम छूट देंगे।",
        "தள்ளுபடி தருகிறோம்.",
    ]
    for bad in bad_examples:
        assert violates_no_promise_policy(bad) is True
        safe = enforce_outgoing_guardrail(bad, "en")
        assert not violates_no_promise_policy(safe)


# === 6. Reminder -> Handoff Lifecycle & Human Takeover Silence ===

async def test_reminder_once_after_30m_then_handoff_and_human_takeover_silences_agent(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_REM", "NDR_REM", preferred_language="hi")
    mock_tms.seed_ndr("AWB_HUMAN", "NDR_HUMAN", preferred_language="en")
    clk = MutableClock(dt.datetime(2026, 12, 23, 6, 0, 0, tzinfo=dt.timezone.utc))
    app, _ = _make_app(tmp_path, mock_tms, clock=clk)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        cid_rem = (await client.post("/api/eval/conversations", json={"awb": "AWB_REM", "tms_api_key": "k1"})).json()["conversation_id"]
        cid_hum = (await client.post("/api/eval/conversations", json={"awb": "AWB_HUMAN", "tms_api_key": "k1"})).json()["conversation_id"]

        # Human takes over cid_hum immediately
        with app.state.session_factory() as session:
            c = session.get(Conversation, cid_hum)
            c.taken_over_by = "fatima"
            session.commit()

        # Customer messages taken-over conversation -> agent MUST stay silent!
        r_hum = await client.post(f"/api/eval/conversations/{cid_hum}/messages", json={"text": "Deliver tomorrow morning"})
        assert r_hum.json()["messages"] == []
        assert mock_tms.writes == []

        # T = 29 min: too early for reminder
        clk.advance_minutes(29)
        assert app.state.engine.process_due_reminders(30) == {"reminded": 0, "handed_off": 0}

        # T = 30 min: 1 reminder sent to cid_rem ONLY (cid_hum skipped because taken over!)
        clk.advance_minutes(1)
        assert app.state.engine.process_due_reminders(30) == {"reminded": 1, "handed_off": 0}

        # T = 45 min: no second reminder
        clk.advance_minutes(15)
        assert app.state.engine.process_due_reminders(30) == {"reminded": 0, "handed_off": 0}

        # T = 60 min: handed off to desk, NO second reminder!
        clk.advance_minutes(15)
        assert app.state.engine.process_due_reminders(30) == {"reminded": 0, "handed_off": 1}

        with app.state.session_factory() as session:
            c_rem = session.get(Conversation, cid_rem)
            assert c_rem.state == "handed_off"
            assert c_rem.outcome_action == "no_reply"
            assert c_rem.handoff_reason == "no_reply_after_reminder"
            agent_msgs = session.execute(
                select(Message).where(Message.conversation_id == cid_rem, Message.sender == "agent")
            ).scalars().all()
            # Exactly 2 agent messages total: opening + 1 reminder
            assert len(agent_msgs) == 2
            assert _DEVANAGARI_RE.search(agent_msgs[1].text)


# === 7. Brand Config Allowed Actions Enforcement ===

async def test_brand_config_blocks_disallowed_action(tmp_path):
    mock_tms = MockTMSServer()
    mock_tms.seed_ndr("AWB_BRAND", "NDR_BRAND", brand="Wakefit", reason_code="COD_NOT_READY")
    app, _ = _make_app(tmp_path, mock_tms)

    # Disable prepaid for Wakefit
    with app.state.session_factory() as session:
        cfg = session.get(BrandConfig, "Wakefit")
        cfg.allowed_actions = ["reattempt", "address_update", "rto"]
        session.commit()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        cid = (await client.post("/api/eval/conversations", json={"awb": "AWB_BRAND", "tms_api_key": "k1"})).json()["conversation_id"]
        r = await client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Send me a UPI link"})
        assert "not enabled" in r.json()["messages"][0]["text"].lower()
        assert mock_tms.writes == []
