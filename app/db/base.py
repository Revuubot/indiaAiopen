from __future__ import annotations

import logging
import time
from typing import Callable, Optional

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


def build_engine(database_url: str) -> Engine:
    kwargs: dict = {"future": True}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        if database_url in ("sqlite://", "sqlite:///:memory:"):
            kwargs["poolclass"] = StaticPool
    else:
        kwargs["pool_pre_ping"] = True
        kwargs["pool_size"] = 10
        kwargs["max_overflow"] = 20

    engine = create_engine(database_url, **kwargs)

    if database_url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.close()

    return engine


def build_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def init_database_with_retry(
    engine: Engine,
    post_init: Optional[Callable[[], None]] = None,
    *,
    max_attempts: int = 8,
    initial_delay_seconds: float = 1.0,
    max_delay_seconds: float = 4.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Initialize schema and optional seed with bounded retry for transient PostgreSQL boot delays."""
    attempts = 1 if engine.url.drivername.startswith("sqlite") else max(1, max_attempts)
    delay = initial_delay_seconds
    for attempt in range(1, attempts + 1):
        try:
            Base.metadata.create_all(engine)
            if post_init is not None:
                post_init()
            return
        except OperationalError as exc:
            if attempt >= attempts:
                raise
            logger.warning(
                "Database not ready on startup (attempt %d/%d): %s — retrying in %.1fs",
                attempt,
                attempts,
                exc,
                delay,
            )
            sleep_fn(delay)
            delay = min(max_delay_seconds, delay * 1.5)
