from __future__ import annotations

from sqlalchemy.orm import Session, sessionmaker

from app.db.models import BrandConfig

DEFAULT_BRANDS: list[dict] = [
    {"brand": "Wakefit", "tone": "warm", "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"], "languages": ["en", "hi", "hinglish", "ta"]},
    {"brand": "Plum", "tone": "friendly", "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"], "languages": ["en", "hi", "hinglish", "ta"]},
    {"brand": "boAt", "tone": "friendly", "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"], "languages": ["en", "hi", "hinglish", "ta"]},
    {"brand": "Sugar Cosmetics", "tone": "friendly", "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"], "languages": ["en", "hi", "hinglish", "ta"]},
    {"brand": "Mamaearth", "tone": "warm", "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"], "languages": ["en", "hi", "hinglish", "ta"]},
    {"brand": "Bewakoof", "tone": "friendly", "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"], "languages": ["en", "hi", "hinglish", "ta"]},
    {"brand": "Lenskart Lite", "tone": "formal", "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"], "languages": ["en", "hi", "hinglish", "ta"]},
    {"brand": "Bombay Shaving Co", "tone": "formal", "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"], "languages": ["en", "hi", "hinglish", "ta"]},
    {"brand": "Snitch", "tone": "friendly", "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"], "languages": ["en", "hi", "hinglish", "ta"]},
    {"brand": "The Souled Store", "tone": "friendly", "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"], "languages": ["en", "hi", "hinglish", "ta"]},
]


def seed_default_brands(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        for cfg in DEFAULT_BRANDS:
            existing = session.get(BrandConfig, cfg["brand"])
            if existing is None:
                session.add(
                    BrandConfig(
                        brand=cfg["brand"],
                        tone=cfg["tone"],
                        allowed_actions=list(cfg["allowed_actions"]),
                        languages=list(cfg["languages"]),
                        voice_enabled=False,
                    )
                )
        session.commit()


def get_brand_config(session: Session, brand: str) -> BrandConfig:
    cfg = session.get(BrandConfig, brand)
    if cfg is not None:
        return cfg
    return BrandConfig(
        brand=brand,
        tone="friendly",
        allowed_actions=["reattempt", "address_update", "prepaid", "rto"],
        languages=["en", "hi", "hinglish", "ta"],
        voice_enabled=False,
    )
