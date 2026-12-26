from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.agent.brands import seed_default_brands
from app.agent.engine import ConversationEngine
from app.api.chat_routes import router as chat_router
from app.api.eval_routes import router as eval_router
from app.api.ops_routes import router as ops_router
from app.config import Settings, get_settings
from app.db.base import Base, build_engine, build_session_factory, init_database_with_retry
from app.llm.client import LLMClient
from app.logging_utils import configure_logging
from app.tms.client import TMSClient
from app.tms.poller import ingest_ndr_record, poll_all_ndrs
from app.tms.rate_limiter import SharedRateLimiter

logger = logging.getLogger(__name__)
FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"


def create_app(
    settings: Optional[Settings] = None,
    *,
    tms_client: Optional[TMSClient] = None,
    llm_client: Optional[LLMClient] = None,
    clock=None,
    enable_background_tasks: bool = True,
) -> FastAPI:
    configure_logging()
    cfg = settings or get_settings()

    engine_db = build_engine(cfg.sqlalchemy_database_url)
    session_factory = build_session_factory(engine_db)
    init_database_with_retry(engine_db, post_init=lambda: seed_default_brands(session_factory))

    rate_limiter = SharedRateLimiter(
        session_factory=session_factory,
        limit_per_min=cfg.tms_rate_limit_per_min,
        poll_write_reserve=5,
    )
    tms = tms_client or TMSClient(
        base_url=cfg.tms_base_url,
        session_factory=session_factory,
        rate_limiter=rate_limiter,
    )
    llm = llm_client or LLMClient(
        provider=cfg.llm_provider,
        model=cfg.llm_model,
        api_key=cfg.llm_api_key,
        session_factory=session_factory,
        input_cost_per_1m_inr=cfg.llm_input_cost_per_1m_inr,
        output_cost_per_1m_inr=cfg.llm_output_cost_per_1m_inr,
    )
    conv_engine = ConversationEngine(
        session_factory=session_factory,
        tms_client=tms,
        llm_client=llm,
        desk_contact=cfg.desk_contact,
        clock=clock,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        bg_tasks: list[asyncio.Task] = []

        async def _reminder_loop():
            while True:
                try:
                    conv_engine.process_due_reminders(cfg.reminder_delay_minutes)
                except Exception as exc:
                    logger.warning("Reminder loop error: %s", exc)
                await asyncio.sleep(30)

        async def _poll_loop():
            while True:
                try:
                    if cfg.tms_api_key:
                        await poll_all_ndrs(
                            tms, session_factory, cfg.tms_api_key, status="open", per_page=50, max_pages=5
                        )
                except Exception as exc:
                    logger.warning("TMS poll loop error: %s", exc)
                await asyncio.sleep(max(30, cfg.tms_poll_interval_seconds))

        if enable_background_tasks:
            bg_tasks.append(asyncio.create_task(_reminder_loop()))
            if cfg.tms_poll_enabled and cfg.tms_api_key:
                bg_tasks.append(asyncio.create_task(_poll_loop()))

        yield

        for t in bg_tasks:
            t.cancel()
        if tms_client is None:
            await tms.aclose()
        if llm_client is None:
            await llm.aclose()
        engine_db.dispose()

    app = FastAPI(title="Dellivery NDR Rescue", version="1.0.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.state.settings = cfg
    app.state.db_engine = engine_db
    app.state.session_factory = session_factory
    app.state.rate_limiter = rate_limiter
    app.state.tms_client = tms
    app.state.llm_client = llm
    app.state.engine = conv_engine
    app.state.eval_key_vault = {}

    if cfg.eval_hooks:
        app.include_router(eval_router)
    app.include_router(chat_router)
    app.include_router(ops_router)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "eval_hooks": cfg.eval_hooks,
            "llm_provider": cfg.llm_provider,
            "llm_model": cfg.llm_model,
            "voice_enabled": False if cfg.eval_hooks else cfg.feature_voice_followup,
            "frontend_built": FRONTEND_DIST.exists(),
        }

    @app.post("/webhooks/tms")
    async def tms_webhook(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        api_key = cfg.tms_api_key
        if not api_key:
            raise HTTPException(status_code=503, detail="TMS_API_KEY not configured")
        ndr_data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        if not isinstance(ndr_data, dict) or "ndr_id" not in ndr_data or "awb" not in ndr_data:
            raise HTTPException(status_code=400, detail="Invalid webhook payload")
        _, created = ingest_ndr_record(session_factory, api_key, ndr_data, source="webhook")
        return {"accepted": True, "created": created}

    # Serve built React SPA on the same single Docker container/port
    if FRONTEND_DIST.exists():
        assets_dir = FRONTEND_DIST / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        index_html = FRONTEND_DIST / "index.html"

        @app.get("/", include_in_schema=False)
        @app.get("/chat", include_in_schema=False)
        @app.get("/chat/{rest:path}", include_in_schema=False)
        @app.get("/ops", include_in_schema=False)
        @app.get("/ops/{rest:path}", include_in_schema=False)
        async def serve_spa(rest: str = ""):
            return FileResponse(str(index_html))

    return app
