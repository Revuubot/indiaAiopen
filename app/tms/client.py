from __future__ import annotations

import asyncio
import datetime as dt
import logging
import random
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import ShipmentEvent, TmsOutbox, utcnow
from app.logging_utils import hash_api_key
from app.tms.idempotency import make_idempotency_key
from app.tms.rate_limiter import SharedRateLimiter

logger = logging.getLogger(__name__)


class TMSClientError(Exception):
    def __init__(self, message: str, status_code: Optional[int] = None, code: Optional[str] = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


@dataclass
class WriteResult:
    ok: bool
    outbox_id: str
    idempotency_key: str
    action: str
    awb: str
    status_code: Optional[int] = None
    response_body: Optional[dict[str, Any]] = None
    attempts: int = 0
    deduplicated: bool = False
    verified_via_timeline: bool = False
    idempotent_replay: bool = False
    error: Optional[str] = None
    attempt_log: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class FaultSpec:
    """Fault injection descriptor for tests and the Failure Demo Panel."""

    fault_type: str  # "lost_response" | "http_500" | "http_429"
    remaining: int = 1
    retry_after: str = "1"
    target_action: Optional[str] = None  # None matches any write action


class FaultInjector:
    """In-client fault injector supporting lost responses after real writes, 500, and 429."""

    def __init__(self, faults: Optional[list[FaultSpec]] = None) -> None:
        self.faults: list[FaultSpec] = list(faults or [])
        self.triggered_events: list[dict[str, Any]] = []

    def consume_before_send(self, action: str) -> Optional[httpx.Response]:
        for spec in self.faults:
            if spec.remaining <= 0:
                continue
            if spec.target_action and spec.target_action != action:
                continue
            if spec.fault_type == "http_500":
                spec.remaining -= 1
                self.triggered_events.append({"fault": "http_500", "action": action})
                return httpx.Response(
                    500,
                    json={"error": {"code": "INJECTED_500", "message": "Injected transient 500"}},
                )
            if spec.fault_type == "http_429":
                spec.remaining -= 1
                self.triggered_events.append(
                    {"fault": "http_429", "action": action, "retry_after": spec.retry_after}
                )
                return httpx.Response(
                    429,
                    headers={"Retry-After": spec.retry_after},
                    json={"error": {"code": "RATE_LIMITED", "message": "Injected 429"}},
                )
        return None

    def consume_after_send_lost_response(self, action: str) -> bool:
        for spec in self.faults:
            if spec.remaining <= 0:
                continue
            if spec.target_action and spec.target_action != action:
                continue
            if spec.fault_type == "lost_response":
                spec.remaining -= 1
                self.triggered_events.append({"fault": "lost_response", "action": action})
                return True
        return False


_ACTION_ENDPOINTS = {
    "reattempt": "reattempt",
    "address": "address",
    "payment_mode": "payment-mode",
    "rto": "rto",
    "opt_out": "opt-out",
}


def verify_action_in_shipment(
    shipment: dict[str, Any],
    action: str,
    body: dict[str, Any],
) -> bool:
    """Verify whether a write already landed on TMS by inspecting GET /v1/shipments/{awb}."""
    if not isinstance(shipment, dict):
        return False
    timeline = shipment.get("timeline") or []

    if action == "reattempt":
        na = shipment.get("next_attempt") or {}
        if na.get("date") == body.get("date") and na.get("slot") == body.get("slot"):
            return True
        needle = f"{body.get('date')} {body.get('slot')}"
        return any(
            ev.get("event") == "REATTEMPT_SCHEDULED" and needle in str(ev.get("detail", ""))
            for ev in timeline
        )

    if action == "address":
        addr = shipment.get("address") or {}
        line1_ok = addr.get("line1") == body.get("line1")
        pin_ok = addr.get("pincode") == body.get("pincode")
        lm = body.get("landmark")
        lm_ok = (not lm) or (addr.get("landmark") == lm)
        if line1_ok and pin_ok and lm_ok:
            return True
        return any(
            ev.get("event") == "ADDRESS_UPDATED"
            and str(body.get("line1", "")) in str(ev.get("detail", ""))
            and str(body.get("pincode", "")) in str(ev.get("detail", ""))
            for ev in timeline
        )

    if action == "payment_mode":
        if shipment.get("payment_mode") in ("PREPAID_PENDING", "PREPAID"):
            return True
        return any(ev.get("event") == "PAYMENT_LINK_SENT" for ev in timeline)

    if action == "rto":
        if shipment.get("status") == "RTO_CONFIRMED":
            return True
        return any(ev.get("event") == "RTO_CONFIRMED" for ev in timeline)

    if action == "opt_out":
        if shipment.get("opted_out") is True:
            return True
        return any(ev.get("event") == "CUSTOMER_OPTED_OUT" for ev in timeline)

    return False


class TMSClient:
    """Resilient, idempotent, rate-limited async TMS client with durable outbox."""

    def __init__(
        self,
        base_url: str,
        session_factory: sessionmaker[Session],
        rate_limiter: SharedRateLimiter,
        http_client: Optional[httpx.AsyncClient] = None,
        max_retries: int = 4,
        base_backoff_seconds: float = 0.4,
        max_backoff_seconds: float = 6.0,
        jitter_seconds: float = 0.25,
        timeout_seconds: float = 15.0,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
        fault_injector: Optional[FaultInjector] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._session_factory = session_factory
        self.rate_limiter = rate_limiter
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout_seconds),
        )
        self.max_retries = max_retries
        self.base_backoff_seconds = base_backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.jitter_seconds = jitter_seconds
        self._sleep = sleep_fn or asyncio.sleep
        self.fault_injector = fault_injector
        self._awb_locks: dict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    def _compute_backoff(self, attempt_idx: int) -> float:
        exp = min(self.max_backoff_seconds, self.base_backoff_seconds * (2 ** attempt_idx))
        jitter = random.uniform(0.0, self.jitter_seconds) if self.jitter_seconds > 0 else 0.0
        return exp + jitter

    async def _request_json(
        self,
        method: str,
        path: str,
        api_key: Optional[str] = None,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        priority: str = "poll",
    ) -> dict[str, Any]:
        """Generic retry-aware request for reads and sandbox/webhook calls."""
        headers: dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        last_err: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            if api_key:
                await self.rate_limiter.acquire(api_key, priority=priority)
            try:
                resp = await self._http.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                last_err = exc
                if attempt < self.max_retries:
                    await self._sleep(self._compute_backoff(attempt))
                    continue
                raise TMSClientError(f"Network error on {method} {path}: {exc}") from exc

            if resp.status_code == 429:
                if api_key:
                    delay = await self.rate_limiter.record_retry_after(
                        api_key, resp.headers.get("Retry-After")
                    )
                else:
                    delay = 2.0
                if attempt < self.max_retries:
                    await self._sleep(delay)
                    continue
                raise TMSClientError("Rate limit exceeded (429)", status_code=429, code="RATE_LIMITED")

            if 500 <= resp.status_code < 600:
                last_err = TMSClientError(f"TMS {resp.status_code} on {method} {path}", status_code=resp.status_code)
                if attempt < self.max_retries:
                    await self._sleep(self._compute_backoff(attempt))
                    continue
                raise last_err

            data = resp.json() if resp.content else {}
            if resp.status_code >= 400:
                err_obj = data.get("error", {}) if isinstance(data, dict) else {}
                raise TMSClientError(
                    err_obj.get("message", f"HTTP {resp.status_code}"),
                    status_code=resp.status_code,
                    code=err_obj.get("code"),
                )
            return data

        raise TMSClientError(f"Request failed after retries: {last_err}")

    # --- Read & Sandbox Endpoints ---

    async def create_sandbox_tenant(self, name: str) -> dict[str, Any]:
        return await self._request_json("POST", "/v1/sandbox/tenants", None, json_body={"name": name})

    async def list_ndrs(
        self,
        api_key: str,
        *,
        status: Optional[str] = "open",
        page: int = 1,
        per_page: int = 50,
        awb: Optional[str] = None,
        priority: str = "poll",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if awb:
            params["awb"] = awb
        else:
            if status:
                params["status"] = status
            params["page"] = page
            params["per_page"] = per_page
        return await self._request_json("GET", "/v1/ndr", api_key, params=params, priority=priority)

    async def get_shipment(self, api_key: str, awb: str, *, priority: str = "write") -> dict[str, Any]:
        return await self._request_json("GET", f"/v1/shipments/{awb}", api_key, priority=priority)

    async def check_pincode(self, api_key: str, pincode: str, *, priority: str = "write") -> dict[str, Any]:
        return await self._request_json("GET", f"/v1/pincodes/{pincode}", api_key, priority=priority)

    async def register_webhook(self, api_key: str, url: str) -> dict[str, Any]:
        return await self._request_json(
            "POST", "/v1/webhooks", api_key, json_body={"url": url}, priority="write"
        )

    async def create_sandbox_ndr(
        self,
        api_key: str,
        *,
        reason_code: str,
        language: Optional[str] = "en",
        customer_name: str = "Demo Customer",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "reason_code": reason_code,
            "customer_name": customer_name,
        }
        if language is not None:
            payload["language"] = language
        return await self._request_json(
            "POST", "/v1/sandbox/ndr", api_key, json_body=payload, priority="write"
        )

    # --- Durable Idempotent Write Execution ---

    async def _verify_on_timeline(
        self,
        api_key: str,
        awb: str,
        action: str,
        body: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        try:
            shipment = await self.get_shipment(api_key, awb, priority="write")
            if verify_action_in_shipment(shipment, action, body):
                return shipment
        except Exception as exc:
            logger.warning("Timeline verification failed for awb=%s action=%s: %s", awb, action, exc)
        return None

    def _record_shipment_event(
        self,
        session: Session,
        tenant_key_hash: str,
        awb: str,
        ndr_id: str,
        event_type: str,
        detail: dict[str, Any],
    ) -> None:
        session.add(
            ShipmentEvent(
                tenant_key_hash=tenant_key_hash,
                awb=awb,
                ndr_id=ndr_id,
                event_type=event_type,
                detail=detail,
            )
        )

    async def execute_write(
        self,
        api_key: str,
        *,
        awb: str,
        ndr_id: str,
        action: str,
        body: dict[str, Any],
        fault_injector: Optional[FaultInjector] = None,
    ) -> WriteResult:
        """Persist Idempotency-Key in outbox BEFORE sending; retry safely; verify timeline on uncertain failure."""
        if action not in _ACTION_ENDPOINTS:
            raise ValueError(f"Unknown TMS write action: {action}")

        endpoint = f"/v1/shipments/{awb}/{_ACTION_ENDPOINTS[action]}"
        key_hash = hash_api_key(api_key)
        idem_key = make_idempotency_key(awb, ndr_id, action, body)
        injector = fault_injector or self.fault_injector
        awb_lock = self._awb_locks[(key_hash, awb)]

        async with awb_lock:
            # Step 1: Store outbox row BEFORE any network send (or deduplicate if already done)
            outbox_id: str
            with self._session_factory() as session:
                existing = session.execute(
                    select(TmsOutbox).where(TmsOutbox.idempotency_key == idem_key)
                ).scalar_one_or_none()
                if existing is not None:
                    if existing.status == "succeeded":
                        return WriteResult(
                            ok=True,
                            outbox_id=existing.id,
                            idempotency_key=idem_key,
                            action=action,
                            awb=awb,
                            status_code=existing.response_status,
                            response_body=existing.response_body,
                            attempts=existing.attempts,
                            deduplicated=True,
                            verified_via_timeline=existing.verified_via_timeline,
                            attempt_log=list(existing.attempt_log or []),
                        )
                    outbox_id = existing.id
                else:
                    row = TmsOutbox(
                        idempotency_key=idem_key,
                        tenant_key_hash=key_hash,
                        awb=awb,
                        ndr_id=ndr_id,
                        action=action,
                        request_body=body,
                        status="pending",
                        attempts=0,
                        attempt_log=[],
                    )
                    session.add(row)
                    try:
                        session.commit()
                        outbox_id = row.id
                    except IntegrityError:
                        session.rollback()
                        existing = session.execute(
                            select(TmsOutbox).where(TmsOutbox.idempotency_key == idem_key)
                        ).scalar_one()
                        if existing.status == "succeeded":
                            return WriteResult(
                                ok=True,
                                outbox_id=existing.id,
                                idempotency_key=idem_key,
                                action=action,
                                awb=awb,
                                status_code=existing.response_status,
                                response_body=existing.response_body,
                                attempts=existing.attempts,
                                deduplicated=True,
                                verified_via_timeline=existing.verified_via_timeline,
                                attempt_log=list(existing.attempt_log or []),
                            )
                        outbox_id = existing.id

            # If another OS worker is currently sending this exact idempotency key, wait briefly
            for _ in range(20):
                with self._session_factory() as session:
                    row = session.get(TmsOutbox, outbox_id)
                    if row is None:
                        break
                    if row.status == "succeeded":
                        return WriteResult(
                            ok=True,
                            outbox_id=row.id,
                            idempotency_key=idem_key,
                            action=action,
                            awb=awb,
                            status_code=row.response_status,
                            response_body=row.response_body,
                            attempts=row.attempts,
                            deduplicated=True,
                            verified_via_timeline=row.verified_via_timeline,
                            attempt_log=list(row.attempt_log or []),
                        )
                    if row.status != "sending":
                        break
                await self._sleep(0.05)

            # Step 2: Execute write with write-priority rate limiting and exact Idempotency-Key reuse
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Idempotency-Key": idem_key,
            }
            had_uncertain = False

            async with self.rate_limiter.write_priority(api_key):
                for retry_idx in range(self.max_retries + 1):
                    await self.rate_limiter.acquire(api_key, priority="write")

                    with self._session_factory() as session:
                        row = session.get(TmsOutbox, outbox_id)
                        assert row is not None
                        row.status = "sending"
                        row.attempts += 1
                        attempt_no = row.attempts
                        session.commit()

                    attempt_entry: dict[str, Any] = {
                        "attempt": attempt_no,
                        "at": utcnow().isoformat(),
                    }

                    try:
                        injected = injector.consume_before_send(action) if injector else None
                        if injected is not None:
                            resp = injected
                        else:
                            resp = await self._http.post(endpoint, json=body, headers=headers)
                            if injector and injector.consume_after_send_lost_response(action):
                                raise httpx.ReadTimeout(
                                    "Simulated lost response after write succeeded on TMS"
                                )
                    except (
                        httpx.TimeoutException,
                        httpx.NetworkError,
                        httpx.RemoteProtocolError,
                    ) as exc:
                        had_uncertain = True
                        attempt_entry["error"] = f"{type(exc).__name__}: {exc}"
                        attempt_entry["uncertain"] = True

                        with self._session_factory() as session:
                            row = session.get(TmsOutbox, outbox_id)
                            assert row is not None
                            row.status = "uncertain"
                            row.last_error = attempt_entry["error"]
                            log_list = list(row.attempt_log or [])
                            log_list.append(attempt_entry)
                            row.attempt_log = log_list
                            session.commit()

                        # Read shipment timeline BEFORE retrying or reporting failure!
                        verified_shipment = await self._verify_on_timeline(api_key, awb, action, body)
                        if verified_shipment is not None:
                            with self._session_factory() as session:
                                row = session.get(TmsOutbox, outbox_id)
                                assert row is not None
                                row.status = "succeeded"
                                row.verified_via_timeline = True
                                row.response_status = 200
                                row.response_body = verified_shipment
                                log_list = list(row.attempt_log or [])
                                log_list.append(
                                    {
                                        "attempt": attempt_no,
                                        "at": utcnow().isoformat(),
                                        "timeline_verified": True,
                                    }
                                )
                                row.attempt_log = log_list
                                self._record_shipment_event(
                                    session,
                                    key_hash,
                                    awb,
                                    ndr_id,
                                    f"tms_write_{action}_verified",
                                    {
                                        "idempotency_key": idem_key,
                                        "attempts": row.attempts,
                                        "verified_via_timeline": True,
                                    },
                                )
                                session.commit()
                                return WriteResult(
                                    ok=True,
                                    outbox_id=row.id,
                                    idempotency_key=idem_key,
                                    action=action,
                                    awb=awb,
                                    status_code=200,
                                    response_body=verified_shipment,
                                    attempts=row.attempts,
                                    verified_via_timeline=True,
                                    attempt_log=list(row.attempt_log or []),
                                )

                        if retry_idx < self.max_retries:
                            await self._sleep(self._compute_backoff(retry_idx))
                            continue
                        break

                    # HTTP response received
                    attempt_entry["status_code"] = resp.status_code
                    is_replay = resp.headers.get("idempotent-replay", "").lower() == "true"
                    if is_replay:
                        attempt_entry["idempotent_replay"] = True

                    try:
                        resp_data = resp.json() if resp.content else {}
                    except Exception:
                        resp_data = {"raw": resp.text[:500]}

                    if 200 <= resp.status_code < 300:
                        with self._session_factory() as session:
                            row = session.get(TmsOutbox, outbox_id)
                            assert row is not None
                            row.status = "succeeded"
                            row.response_status = resp.status_code
                            row.response_body = resp_data
                            row.last_error = None
                            log_list = list(row.attempt_log or [])
                            log_list.append(attempt_entry)
                            row.attempt_log = log_list
                            self._record_shipment_event(
                                session,
                                key_hash,
                                awb,
                                ndr_id,
                                f"tms_write_{action}_succeeded",
                                {
                                    "idempotency_key": idem_key,
                                    "status_code": resp.status_code,
                                    "attempts": row.attempts,
                                    "idempotent_replay": is_replay,
                                },
                            )
                            session.commit()
                            return WriteResult(
                                ok=True,
                                outbox_id=row.id,
                                idempotency_key=idem_key,
                                action=action,
                                awb=awb,
                                status_code=resp.status_code,
                                response_body=resp_data,
                                attempts=row.attempts,
                                idempotent_replay=is_replay,
                                attempt_log=list(row.attempt_log or []),
                            )

                    if resp.status_code == 429:
                        delay = await self.rate_limiter.record_retry_after(
                            api_key, resp.headers.get("Retry-After")
                        )
                        attempt_entry["retry_after"] = delay
                        with self._session_factory() as session:
                            row = session.get(TmsOutbox, outbox_id)
                            assert row is not None
                            row.status = "pending"
                            row.last_error = f"429 Retry-After={delay}s"
                            log_list = list(row.attempt_log or [])
                            log_list.append(attempt_entry)
                            row.attempt_log = log_list
                            session.commit()
                        if retry_idx < self.max_retries:
                            await self._sleep(delay)
                            continue
                        break

                    if 500 <= resp.status_code < 600:
                        had_uncertain = True
                        attempt_entry["error"] = f"HTTP {resp.status_code}"
                        with self._session_factory() as session:
                            row = session.get(TmsOutbox, outbox_id)
                            assert row is not None
                            row.status = "pending"
                            row.last_error = attempt_entry["error"]
                            log_list = list(row.attempt_log or [])
                            log_list.append(attempt_entry)
                            row.attempt_log = log_list
                            session.commit()
                        if retry_idx < self.max_retries:
                            await self._sleep(self._compute_backoff(retry_idx))
                            continue
                        break

                    # Deterministic 4xx (non-429): do not retry
                    err_msg = (
                        resp_data.get("error", {}).get("message", f"HTTP {resp.status_code}")
                        if isinstance(resp_data, dict)
                        else f"HTTP {resp.status_code}"
                    )
                    attempt_entry["error"] = err_msg
                    with self._session_factory() as session:
                        row = session.get(TmsOutbox, outbox_id)
                        assert row is not None
                        row.status = "failed"
                        row.response_status = resp.status_code
                        row.response_body = resp_data
                        row.last_error = err_msg
                        log_list = list(row.attempt_log or [])
                        log_list.append(attempt_entry)
                        row.attempt_log = log_list
                        self._record_shipment_event(
                            session,
                            key_hash,
                            awb,
                            ndr_id,
                            f"tms_write_{action}_failed",
                            {
                                "idempotency_key": idem_key,
                                "status_code": resp.status_code,
                                "error": err_msg,
                            },
                        )
                        session.commit()
                        return WriteResult(
                            ok=False,
                            outbox_id=row.id,
                            idempotency_key=idem_key,
                            action=action,
                            awb=awb,
                            status_code=resp.status_code,
                            response_body=resp_data,
                            attempts=row.attempts,
                            error=err_msg,
                            attempt_log=list(row.attempt_log or []),
                        )

                # Retries exhausted: if we had any uncertain / 5xx outcome, inspect timeline one final time!
                if had_uncertain:
                    verified_shipment = await self._verify_on_timeline(api_key, awb, action, body)
                    if verified_shipment is not None:
                        with self._session_factory() as session:
                            row = session.get(TmsOutbox, outbox_id)
                            assert row is not None
                            row.status = "succeeded"
                            row.verified_via_timeline = True
                            row.response_status = 200
                            row.response_body = verified_shipment
                            log_list = list(row.attempt_log or [])
                            log_list.append(
                                {
                                    "attempt": row.attempts,
                                    "at": utcnow().isoformat(),
                                    "timeline_verified": True,
                                    "final_check": True,
                                }
                            )
                            row.attempt_log = log_list
                            session.commit()
                            return WriteResult(
                                ok=True,
                                outbox_id=row.id,
                                idempotency_key=idem_key,
                                action=action,
                                awb=awb,
                                status_code=200,
                                response_body=verified_shipment,
                                attempts=row.attempts,
                                verified_via_timeline=True,
                                attempt_log=list(row.attempt_log or []),
                            )

                with self._session_factory() as session:
                    row = session.get(TmsOutbox, outbox_id)
                    assert row is not None
                    row.status = "failed"
                    err_msg = row.last_error or "TMS write failed after retries"
                    self._record_shipment_event(
                        session,
                        key_hash,
                        awb,
                        ndr_id,
                        f"tms_write_{action}_failed",
                        {"idempotency_key": idem_key, "attempts": row.attempts, "error": err_msg},
                    )
                    session.commit()
                    return WriteResult(
                        ok=False,
                        outbox_id=row.id,
                        idempotency_key=idem_key,
                        action=action,
                        awb=awb,
                        attempts=row.attempts,
                        error=err_msg,
                        attempt_log=list(row.attempt_log or []),
                    )

    # --- Typed Write Helpers ---

    async def write_reattempt(
        self,
        api_key: str,
        *,
        awb: str,
        ndr_id: str,
        date_str: str,
        slot: str,
        note: str = "",
        fault_injector: Optional[FaultInjector] = None,
    ) -> WriteResult:
        return await self.execute_write(
            api_key,
            awb=awb,
            ndr_id=ndr_id,
            action="reattempt",
            body={"date": date_str, "slot": slot, "note": note},
            fault_injector=fault_injector,
        )

    async def write_address(
        self,
        api_key: str,
        *,
        awb: str,
        ndr_id: str,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        fault_injector: Optional[FaultInjector] = None,
    ) -> WriteResult:
        return await self.execute_write(
            api_key,
            awb=awb,
            ndr_id=ndr_id,
            action="address",
            body={
                "line1": line1,
                "landmark": landmark,
                "city": city,
                "pincode": pincode,
            },
            fault_injector=fault_injector,
        )

    async def write_payment_mode(
        self,
        api_key: str,
        *,
        awb: str,
        ndr_id: str,
        mode: str = "prepaid",
        fault_injector: Optional[FaultInjector] = None,
    ) -> WriteResult:
        return await self.execute_write(
            api_key,
            awb=awb,
            ndr_id=ndr_id,
            action="payment_mode",
            body={"mode": mode},
            fault_injector=fault_injector,
        )

    async def write_rto(
        self,
        api_key: str,
        *,
        awb: str,
        ndr_id: str,
        reason: str,
        fault_injector: Optional[FaultInjector] = None,
    ) -> WriteResult:
        return await self.execute_write(
            api_key,
            awb=awb,
            ndr_id=ndr_id,
            action="rto",
            body={"reason": reason},
            fault_injector=fault_injector,
        )

    async def write_opt_out(
        self,
        api_key: str,
        *,
        awb: str,
        ndr_id: str,
        fault_injector: Optional[FaultInjector] = None,
    ) -> WriteResult:
        return await self.execute_write(
            api_key,
            awb=awb,
            ndr_id=ndr_id,
            action="opt_out",
            body={},
            fault_injector=fault_injector,
        )
