from __future__ import annotations

import asyncio
import datetime as dt
from collections import defaultdict
from contextlib import asynccontextmanager
from email.utils import parsedate_to_datetime
from typing import AsyncIterator, Awaitable, Callable, Optional

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import TmsOutbox, TmsRateLimitHit, TmsRateLimitState
from app.logging_utils import hash_api_key


def _ensure_utc(value: Optional[dt.datetime]) -> Optional[dt.datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def parse_retry_after(header_value: Optional[str], now: dt.datetime) -> float:
    """Parse Retry-After header (seconds or HTTP-date); default 2.0s if invalid."""
    if not header_value:
        return 2.0
    raw = header_value.strip()
    try:
        secs = float(raw)
        return max(0.05, min(secs, 120.0))
    except ValueError:
        pass
    try:
        target = _ensure_utc(parsedate_to_datetime(raw))
        if target is not None:
            delta = (target - _ensure_utc(now)).total_seconds()
            return max(0.05, min(delta, 120.0))
    except Exception:
        pass
    return 2.0


class SharedRateLimiter:
    """Per-API-key sliding-window rate limiter shared across workers via Postgres/DB.

    - Enforces `limit_per_min` (default 25/min) per API key hash.
    - Gives `write` requests strict priority over `poll` requests.
    - Honors 429 `Retry-After` globally across all workers for that API key.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        limit_per_min: int = 25,
        window_seconds: float = 60.0,
        poll_write_reserve: int = 5,
        clock: Optional[Callable[[], dt.datetime]] = None,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
    ) -> None:
        self._session_factory = session_factory
        self.limit_per_min = limit_per_min
        self.window_seconds = window_seconds
        self.poll_write_reserve = min(poll_write_reserve, max(0, limit_per_min - 1))
        self._clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self._sleep = sleep_fn or asyncio.sleep
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._local_pending_writes: dict[str, int] = defaultdict(int)

    def _get_or_create_state(self, session: Session, key_hash: str, for_update: bool = True) -> TmsRateLimitState:
        stmt = select(TmsRateLimitState).where(TmsRateLimitState.key_hash == key_hash)
        if for_update and session.bind is not None and session.bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        state = session.execute(stmt).scalar_one_or_none()
        if state is None:
            state = TmsRateLimitState(key_hash=key_hash, pending_writes=0, blocked_until=None)
            session.add(state)
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                state = session.execute(stmt).scalar_one()
        return state

    @asynccontextmanager
    async def write_priority(self, api_key: str) -> AsyncIterator[None]:
        """Mark a write as active/queued for this key so polls yield immediately."""
        key_hash = hash_api_key(api_key)
        self._local_pending_writes[key_hash] += 1
        lock = self._locks[key_hash]
        async with lock:
            with self._session_factory() as session:
                state = self._get_or_create_state(session, key_hash)
                state.pending_writes = max(0, state.pending_writes) + 1
                session.commit()
        try:
            yield
        finally:
            self._local_pending_writes[key_hash] = max(0, self._local_pending_writes[key_hash] - 1)
            async with lock:
                with self._session_factory() as session:
                    state = self._get_or_create_state(session, key_hash)
                    state.pending_writes = max(0, state.pending_writes - 1)
                    session.commit()

    async def record_retry_after(self, api_key: str, retry_after_header: Optional[str]) -> float:
        """Persist a shared 429 cooldown for this API key across all workers."""
        key_hash = hash_api_key(api_key)
        now = _ensure_utc(self._clock())
        delay = parse_retry_after(retry_after_header, now)
        target = now + dt.timedelta(seconds=delay)
        lock = self._locks[key_hash]
        async with lock:
            with self._session_factory() as session:
                state = self._get_or_create_state(session, key_hash)
                existing = _ensure_utc(state.blocked_until)
                if existing is None or target > existing:
                    state.blocked_until = target
                session.commit()
        return delay

    async def acquire(self, api_key: str, priority: str = "poll") -> None:
        """Wait until a rate-limit slot is available for `api_key`, then reserve it."""
        if priority not in ("write", "poll"):
            raise ValueError(f"Unsupported priority: {priority}")
        key_hash = hash_api_key(api_key)
        lock = self._locks[key_hash]

        while True:
            wait_seconds = 0.0
            async with lock:
                now = _ensure_utc(self._clock())
                with self._session_factory() as session:
                    state = self._get_or_create_state(session, key_hash)

                    # 1. Respect shared 429 Retry-After cooldown
                    blocked_until = _ensure_utc(state.blocked_until)
                    if blocked_until is not None and now < blocked_until:
                        wait_seconds = max(0.01, (blocked_until - now).total_seconds())
                        session.commit()
                    else:
                        # 2. Writes always go before polling
                        if priority == "poll":
                            inflight_outbox = session.execute(
                                select(func.count(TmsOutbox.id)).where(
                                    TmsOutbox.tenant_key_hash == key_hash,
                                    TmsOutbox.status.in_(("pending", "sending", "uncertain")),
                                )
                            ).scalar_one()
                            if (
                                self._local_pending_writes[key_hash] > 0
                                or state.pending_writes > 0
                                or inflight_outbox > 0
                            ):
                                wait_seconds = 0.05
                                session.commit()

                        if wait_seconds == 0.0:
                            cutoff = now - dt.timedelta(seconds=self.window_seconds)
                            session.execute(
                                delete(TmsRateLimitHit).where(
                                    TmsRateLimitHit.key_hash == key_hash,
                                    TmsRateLimitHit.called_at <= cutoff,
                                )
                            )
                            hits = (
                                session.execute(
                                    select(TmsRateLimitHit.called_at)
                                    .where(TmsRateLimitHit.key_hash == key_hash)
                                    .order_by(TmsRateLimitHit.called_at.asc())
                                )
                                .scalars()
                                .all()
                            )
                            cap = (
                                self.limit_per_min
                                if priority == "write"
                                else max(1, self.limit_per_min - self.poll_write_reserve)
                            )
                            if len(hits) < cap:
                                session.add(
                                    TmsRateLimitHit(
                                        key_hash=key_hash,
                                        called_at=now,
                                        priority=priority,
                                    )
                                )
                                session.commit()
                                return
                            oldest = _ensure_utc(hits[0])
                            wait_seconds = max(
                                0.02,
                                (oldest + dt.timedelta(seconds=self.window_seconds) - now).total_seconds()
                                + 0.01,
                            )
                            session.commit()

            await self._sleep(wait_seconds)
