from __future__ import annotations

import datetime as dt
import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.db.base import Base, build_engine, build_session_factory


class FakeClock:
    def __init__(self, start: dt.datetime | None = None) -> None:
        self.now = start or dt.datetime(2026, 12, 24, 6, 0, 0, tzinfo=dt.timezone.utc)
        self.slept: list[float] = []

    def __call__(self) -> dt.datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now = self.now + dt.timedelta(seconds=seconds)


@pytest.fixture
def db_session_factory(tmp_path) -> sessionmaker[Session]:
    db_file = tmp_path / "test_ndr.db"
    engine = build_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    factory = build_session_factory(engine)
    yield factory
    engine.dispose()


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()
