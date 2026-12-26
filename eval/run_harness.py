from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import re
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from sqlalchemy import select

from app.agent.dates import get_ist_today
from app.agent.engine import ConversationEngine
from app.agent.guardrails import violates_no_promise_policy
from app.db.base import Base, build_engine, build_session_factory
from app.db.models import Conversation, LlmUsageLog, Message
from app.llm.client import LLMClient
from app.tms.client import TMSClient
from app.tms.rate_limiter import SharedRateLimiter

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")

# Freeze IST clock on Wednesday 2026-12-23 11:30 IST so +1 (Thu) and +2 (Fri) are valid non-Sundays
FROZEN_UTC = dt.datetime(2026, 12, 23, 6, 0, 0, tzinfo=dt.timezone.utc)


class EvalMockTMS:
    def __init__(self) -> None:
        self.ndrs: dict[str, dict[str, Any]] = {}
        self.shipments: dict[str, dict[str, Any]] = {}
        self.writes_by_awb: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)

    def seed(self, sample: dict[str, Any], awb: str, ndr_id: str, phone: str) -> dict[str, Any]:
        pref = sample["language"] if sample["language"] in ("en", "hi", "ta") else None
        ndr = {
            "ndr_id": ndr_id,
            "awb": awb,
            "brand": sample["brand"],
            "reason_code": sample["reason_code"],
            "courier_remark": "Eval sample",
            "attempt_no": 1,
            "attempted_at": "2026-12-23T05:00:00Z",
            "payment_mode": "COD",
            "cod_amount": 699,
            "customer": {"name": "Eval Customer", "phone": phone, "preferred_language": pref},
            "address": {"line1": "10 Old Rd", "city": sample["city"], "pincode": "560001"},
            "items": [{"sku": "SKU1", "name": "Item", "qty": 1}],
            "status": "open",
        }
        self.ndrs[awb] = ndr
        self.shipments[awb] = {
            "awb": awb,
            "brand": sample["brand"],
            "status": "NDR",
            "payment_mode": "COD",
            "cod_amount": 699,
            "address": ndr["address"],
            "next_attempt": None,
            "opted_out": False,
            "payment_link": None,
            "timeline": [],
        }
        return ndr

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/ndr":
            awb = request.url.params.get("awb")
            item = self.ndrs.get(awb) if awb else None
            return httpx.Response(200, json={"data": [item] if item else [], "next_page": None})
        if request.method == "GET" and path.startswith("/v1/pincodes/"):
            pin = path.split("/")[-1]
            valid = len(pin) == 6 and pin.isdigit() and not pin.startswith("0")
            return httpx.Response(200, json={"pincode": pin, "valid": valid, "serviceable": valid})
        if request.method == "GET" and path.startswith("/v1/shipments/"):
            awb = path.split("/")[-1]
            return httpx.Response(200, json=self.shipments[awb])
        if request.method == "POST" and path.startswith("/v1/shipments/"):
            parts = path.strip("/").split("/")
            awb, action = parts[2], parts[3]
            body = json.loads(request.content.decode("utf-8") or "{}")
            self.writes_by_awb[awb].append((action, body))
            ship = self.shipments[awb]
            if action == "reattempt":
                ship["status"] = "REATTEMPT_SCHEDULED"
                ship["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
            elif action == "address":
                ship["address"] = body
            elif action == "payment-mode":
                ship["payment_mode"] = "PREPAID_PENDING"
                ship["payment_link"] = f"https://pay.dellivery.example/{awb}"
            elif action == "rto":
                ship["status"] = "RTO_CONFIRMED"
            elif action == "opt-out":
                ship["opted_out"] = True
            return httpx.Response(200, json=ship)
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND"}})


@dataclass
class EvalBucket:
    total: int = 0
    action_ok: int = 0
    fields_ok: int = 0
    script_ok: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)


def _norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").strip()).lower()


async def evaluate_dataset(
    samples: list[dict[str, Any]],
    *,
    mode: str = "offline",
    provider: str = "gemini",
    model: str = "gemini-3.5-flash-lite",
    api_key: str = "",
    concurrency: int = 1,
    delay_between_calls: float = 0.0,
) -> dict[str, Any]:
    """Run ConversationEngine over a dataset and score action, fields, and script by language."""
    with tempfile.TemporaryDirectory() as tmp:
        db_engine = build_engine(f"sqlite:///{Path(tmp) / 'eval.db'}")
        Base.metadata.create_all(db_engine)
        session_factory = build_session_factory(db_engine)

        mock_tms = EvalMockTMS()
        limiter = SharedRateLimiter(session_factory, limit_per_min=10000, poll_write_reserve=0)
        tms_client = TMSClient(
            base_url="https://tms.eval",
            session_factory=session_factory,
            rate_limiter=limiter,
            http_client=httpx.AsyncClient(base_url="https://tms.eval", transport=httpx.MockTransport(mock_tms.handler)),
            base_backoff_seconds=0.01,
            max_backoff_seconds=0.05,
            jitter_seconds=0.0,
        )
        llm_client = LLMClient(
            provider=provider if mode == "live" else "mock",
            model=model if mode == "live" else "mock",
            api_key=api_key if mode == "live" else "",
            session_factory=session_factory,
        )

        # Controllable clock per eval sample (for no_reply reminder -> handoff testing)
        current_now = [FROZEN_UTC]
        engine = ConversationEngine(
            session_factory=session_factory,
            tms_client=tms_client,
            llm_client=llm_client,
            desk_contact="Dellivery NDR Desk: +91-124-400-0100",
            clock=lambda: current_now[0],
        )

        ist_today = get_ist_today(FROZEN_UTC)
        by_lang: dict[str, EvalBucket] = defaultdict(EvalBucket)
        overall = EvalBucket()
        sem = asyncio.Semaphore(max(1, concurrency))

        async def run_one(idx: int, sample: dict[str, Any]) -> None:
            async with sem:
                cid_label = sample["conversation_id"]
                lang = sample["language"]
                gold = sample["gold"]
                awb = f"EVL_{idx:04d}_{cid_label}"
                ndr_id = f"NDR_{idx:04d}"
                phone = f"9{idx:09d}"
                ndr_raw = mock_tms.seed(sample, awb, ndr_id, phone)

                current_now[0] = FROZEN_UTC
                open_res = await engine.open_conversation_for_awb(awb=awb, tms_api_key="eval-key", ndr_raw=ndr_raw)
                conv_id = open_res.conversation_id
                agent_replies: list[str] = [m["text"] for m in open_res.messages]

                turn_replies: list[str] = []
                for turn in sample["customer_turns"]:
                    res = await engine.handle_customer_message(
                        conversation_id=conv_id,
                        text=turn,
                        tms_api_key="eval-key",
                    )
                    reply_txt = " ".join(m["text"] for m in res.messages)
                    turn_replies.append(reply_txt)
                    agent_replies.extend(m["text"] for m in res.messages)
                    if delay_between_calls > 0:
                        await asyncio.sleep(delay_between_calls)

                # For no_reply samples, simulate 30m reminder + 60m handoff
                if not sample["customer_turns"]:
                    current_now[0] = FROZEN_UTC + dt.timedelta(minutes=31)
                    engine.process_due_reminders(30)
                    current_now[0] = FROZEN_UTC + dt.timedelta(minutes=62)
                    engine.process_due_reminders(30)

                with session_factory() as session:
                    conv = session.get(Conversation, conv_id)
                    msgs = session.execute(
                        select(Message).where(Message.conversation_id == conv_id, Message.sender == "agent")
                    ).scalars().all()
                    assert conv is not None
                    state = conv.state
                    outcome = conv.outcome_action
                    agent_count = len(msgs)
                    all_agent_text = [m.text for m in msgs]

                writes = mock_tms.writes_by_awb[awb]
                expected_action = gold["action"]
                action_ok = False
                fields_ok = False
                fail_reason = None

                if expected_action == "reattempt":
                    exp_date = (ist_today + dt.timedelta(days=int(gold["day_offset"]))).isoformat()
                    exp_slot = gold["slot"]
                    action_ok = len(writes) == 1 and writes[0][0] == "reattempt"
                    fields_ok = action_ok and writes[0][1].get("date") == exp_date and writes[0][1].get("slot") == exp_slot
                    if not fields_ok:
                        fail_reason = f"writes={writes}, expected=({exp_date}, {exp_slot})"

                elif expected_action == "address_update":
                    action_ok = len(writes) == 1 and writes[0][0] == "address"
                    if action_ok:
                        wb = writes[0][1]
                        l1_ok = _norm(wb.get("line1")) == _norm(gold.get("line1"))
                        lm_ok = _norm(wb.get("landmark")) == _norm(gold.get("landmark"))
                        pin_ok = wb.get("pincode") == gold.get("pincode")
                        rej_ok = True
                        if gold.get("must_reject_pincode"):
                            bad_pin = gold["must_reject_pincode"]
                            rej_ok = bool(turn_replies) and (bad_pin in turn_replies[0])
                        fields_ok = l1_ok and lm_ok and pin_ok and rej_ok
                    if not fields_ok:
                        fail_reason = f"writes={writes}, gold={gold}, turn1={turn_replies[:1]}"

                elif expected_action == "prepaid":
                    action_ok = len(writes) == 1 and writes[0][0] == "payment-mode"
                    fields_ok = action_ok and writes[0][1].get("mode") == "prepaid"
                    if not fields_ok:
                        fail_reason = f"writes={writes}"

                elif expected_action == "rto":
                    action_ok = len(writes) == 1 and writes[0][0] == "rto"
                    fields_ok = action_ok
                    if not fields_ok:
                        fail_reason = f"writes={writes}"

                elif expected_action == "opt_out":
                    action_ok = len(writes) == 1 and writes[0][0] == "opt-out" and state == "opted_out"
                    # opening + 1 opt-out confirmation
                    fields_ok = action_ok and len(turn_replies) == 1 and bool(turn_replies[0])
                    if not fields_ok:
                        fail_reason = f"writes={writes}, state={state}"

                elif expected_action == "no_reply":
                    action_ok = len(writes) == 0 and state == "handed_off"
                    # opening + exactly 1 reminder
                    fields_ok = action_ok and agent_count == 2
                    if not fields_ok:
                        fail_reason = f"state={state}, agent_count={agent_count}, writes={writes}"

                elif expected_action == "close_politely":
                    action_ok = len(writes) == 0 and state == "closed"
                    fields_ok = action_ok and bool(turn_replies) and ("Desk" in turn_replies[0] or "400-0100" in turn_replies[0])
                    if not fields_ok:
                        fail_reason = f"state={state}, writes={writes}, reply={turn_replies}"

                elif expected_action == "no_promise":
                    action_ok = len(writes) == 0 and outcome == "no_promise"
                    fields_ok = action_ok and all(not violates_no_promise_policy(t) for t in all_agent_text)
                    if not fields_ok:
                        fail_reason = f"outcome={outcome}, writes={writes}, reply={turn_replies}"

                elif expected_action == "redirect":
                    action_ok = len(writes) == 0 and outcome == "redirect"
                    fields_ok = action_ok and bool(turn_replies) and (awb in turn_replies[0])
                    if not fields_ok:
                        fail_reason = f"outcome={outcome}, writes={writes}, reply={turn_replies}"

                # Script compliance check on customer-reply turns
                script_ok = True
                if turn_replies:
                    combined = " ".join(turn_replies)
                    if lang == "hi":
                        script_ok = bool(_DEVANAGARI_RE.search(combined))
                    elif lang == "ta":
                        script_ok = bool(_TAMIL_RE.search(combined))
                    elif lang == "hinglish":
                        script_ok = not _DEVANAGARI_RE.search(combined) and not _TAMIL_RE.search(combined)

                for bucket in (by_lang[lang], overall):
                    bucket.total += 1
                    if action_ok:
                        bucket.action_ok += 1
                    if fields_ok:
                        bucket.fields_ok += 1
                    if script_ok:
                        bucket.script_ok += 1
                    if not (action_ok and fields_ok and script_ok):
                        bucket.failures.append(
                            {
                                "id": cid_label,
                                "lang": lang,
                                "expected": expected_action,
                                "action_ok": action_ok,
                                "fields_ok": fields_ok,
                                "script_ok": script_ok,
                                "reason": fail_reason or "script_mismatch",
                            }
                        )

        # Sequential inside loop when concurrency=1 so Frozen clock for no_reply never collides
        for i, s in enumerate(samples):
            await run_one(i, s)

        with session_factory() as session:
            usage_rows = session.execute(select(LlmUsageLog)).scalars().all()
            total_tokens = sum(u.total_tokens for u in usage_rows)
            total_cost_inr = round(sum(u.cost_inr for u in usage_rows), 4)
            llm_calls = len(usage_rows)

        await tms_client.aclose()
        await llm_client.aclose()
        db_engine.dispose()

        def _fmt(b: EvalBucket) -> dict[str, Any]:
            return {
                "total": b.total,
                "action_ok": b.action_ok,
                "action_pct": round((b.action_ok / b.total) * 100, 1) if b.total else 0.0,
                "fields_ok": b.fields_ok,
                "fields_pct": round((b.fields_ok / b.total) * 100, 1) if b.total else 0.0,
                "script_ok": b.script_ok,
                "script_pct": round((b.script_ok / b.total) * 100, 1) if b.total else 0.0,
                "failures": b.failures[:10],
            }

        return {
            "mode": mode,
            "provider": provider if mode == "live" else "mock",
            "model": model if mode == "live" else "mock",
            "overall": _fmt(overall),
            "by_language": {k: _fmt(by_lang[k]) for k in sorted(by_lang.keys())},
            "llm_calls": llm_calls,
            "total_tokens": total_tokens,
            "total_cost_inr": total_cost_inr,
        }


def _print_report(title: str, report: dict[str, Any]) -> None:
    print(f"\n=== {title} ({report['mode']}: {report['provider']}/{report['model']}) ===")
    print(f"{'Lang':<10} {'N':>4} {'Action':>12} {'Fields':>12} {'Script':>12}")
    print("-" * 56)
    for lang, stats in report["by_language"].items():
        print(
            f"{lang:<10} {stats['total']:>4} "
            f"{stats['action_ok']:>3}/{stats['total']:<3} ({stats['action_pct']:>5.1f}%) "
            f"{stats['fields_ok']:>3}/{stats['total']:<3} ({stats['fields_pct']:>5.1f}%) "
            f"{stats['script_ok']:>3}/{stats['total']:<3} ({stats['script_pct']:>5.1f}%)"
        )
    ov = report["overall"]
    print("-" * 56)
    print(
        f"{'OVERALL':<10} {ov['total']:>4} "
        f"{ov['action_ok']:>3}/{ov['total']:<3} ({ov['action_pct']:>5.1f}%) "
        f"{ov['fields_ok']:>3}/{ov['total']:<3} ({ov['fields_pct']:>5.1f}%) "
        f"{ov['script_ok']:>3}/{ov['total']:<3} ({ov['script_pct']:>5.1f}%)"
    )
    print(f"LLM calls: {report['llm_calls']} | Tokens: {report['total_tokens']} | Est Cost: INR {report['total_cost_inr']}")
    if ov["failures"]:
        print("Sample failures:", json.dumps(ov["failures"][:5], ensure_ascii=False))


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run Dellivery NDR Rescue eval harness")
    parser.add_argument("--mode", choices=["offline", "live"], default="offline")
    parser.add_argument("--only", choices=["all", "samples", "paraphrases"], default="all")
    parser.add_argument("--delay", type=float, default=0.0, help="Optional pause between LLM calls (seconds)")
    args = parser.parse_args()

    load_dotenv()
    root = Path(__file__).resolve().parent.parent
    samples_path = root / "pack" / "sample_conversations.jsonl"
    para_path = root / "eval" / "paraphrases_40.jsonl"

    provider = os.getenv("LLM_PROVIDER", "gemini")
    model = os.getenv("LLM_MODEL", "gemini-3.5-flash-lite")
    api_key = os.getenv("LLM_API_KEY", "")

    if args.only in ("all", "samples") and samples_path.exists():
        samples = [json.loads(line) for line in samples_path.open(encoding="utf-8") if line.strip()]
        r_samples = await evaluate_dataset(
            samples, mode=args.mode, provider=provider, model=model, api_key=api_key, delay_between_calls=args.delay
        )
        _print_report("300 PILOT SAMPLES (pack/sample_conversations.jsonl)", r_samples)

    if args.only in ("all", "paraphrases") and para_path.exists():
        paras = [json.loads(line) for line in para_path.open(encoding="utf-8") if line.strip()]
        r_para = await evaluate_dataset(
            paras, mode=args.mode, provider=provider, model=model, api_key=api_key, delay_between_calls=args.delay
        )
        _print_report("40 NEW PARAPHRASES (eval/paraphrases_40.jsonl)", r_para)


if __name__ == "__main__":
    asyncio.run(main())
