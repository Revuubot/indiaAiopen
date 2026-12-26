from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy.exc import OperationalError

from app.db.base import Base, init_database_with_retry


def test_init_database_retries_transient_postgres_operational_error():
    fake_engine = SimpleNamespace(url=SimpleNamespace(drivername="postgresql+psycopg"))
    calls = {"create": 0, "seed": 0}
    sleeps: list[float] = []

    def flaky_create_all(_engine):
        calls["create"] += 1
        if calls["create"] < 3:
            raise OperationalError("CREATE TABLE", {}, Exception("database system is starting up"))

    def seed():
        calls["seed"] += 1

    with patch.object(Base.metadata, "create_all", side_effect=flaky_create_all):
        init_database_with_retry(
            fake_engine,  # type: ignore[arg-type]
            post_init=seed,
            max_attempts=5,
            initial_delay_seconds=0.5,
            max_delay_seconds=2.0,
            sleep_fn=sleeps.append,
        )

    assert calls == {"create": 3, "seed": 1}
    assert sleeps == [0.5, 0.75]


def test_init_database_raises_after_exhausting_retries():
    fake_engine = SimpleNamespace(url=SimpleNamespace(drivername="postgresql+psycopg"))
    sleeps: list[float] = []

    def always_fail(_engine):
        raise OperationalError("CREATE TABLE", {}, Exception("connection refused"))

    with patch.object(Base.metadata, "create_all", side_effect=always_fail):
        with pytest.raises(OperationalError):
            init_database_with_retry(
                fake_engine,  # type: ignore[arg-type]
                max_attempts=3,
                initial_delay_seconds=0.25,
                sleep_fn=sleeps.append,
            )

    assert len(sleeps) == 2
