"""
Voice Companion Platform — FastAPI entry point.

Startup sequence:
1. Connect to PostgreSQL
2. Create tables if they don't exist
3. Seed personas from JSON files (idempotent)
4. Load persona cache into memory
5. Register API routers

Shutdown:
1. Gracefully stop all active calls
2. Close Telnyx HTTP client
3. Close DB connection pool
"""

import logging
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.database import close_db, init_db

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── Startup ───────────────────────────────────────────────────────
    logger.info("Starting Voice Companion Platform", environment=settings.environment)

    # Initialize database tables
    await init_db()
    logger.info("Database initialized")

    # Seed personas from JSON files into DB (idempotent)
    from app.database import AsyncSessionLocal
    from app.voice.personas import seed_personas

    async with AsyncSessionLocal() as db:
        await seed_personas(db)

    # Load persona cache into memory
    from app.voice.personas import persona_cache

    await persona_cache.load_all()
    logger.info("Persona cache loaded", count=len(persona_cache.all_active()))

    yield  # ← application runs here

    # ── Shutdown ──────────────────────────────────────────────────────
    logger.info("Shutting down Voice Companion Platform")

    from app.voice.call_manager import call_manager

    await call_manager.shutdown_all()

    from app.services.telnyx_service import close_client

    await close_client()
    await close_db()
    logger.info("Shutdown complete")


def create_app() -> FastAPI:
    app = FastAPI(
        title="Voice Companion Platform",
        description="AI-powered phone companions for loneliness across all age groups",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if not settings.is_production else None,
        redoc_url="/redoc" if not settings.is_production else None,
    )

    # CORS — restrict in production
    origins = ["*"] if not settings.is_production else [f"https://{settings.public_host}"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ── Register routers ──────────────────────────────────────────────
    from app.routers.webhooks import router as webhooks_router
    from app.routers.stripe_webhooks import router as stripe_router
    from app.routers.subscriptions import router as subscriptions_router
    from app.routers.admin import router as admin_router

    app.include_router(webhooks_router)
    app.include_router(stripe_router)
    app.include_router(subscriptions_router)
    app.include_router(admin_router)

    # ── Health check ──────────────────────────────────────────────────
    @app.get("/health", tags=["health"])
    async def health():
        from app.voice.call_manager import call_manager
        from app.voice.personas import persona_cache

        return {
            "status": "ok",
            "environment": settings.environment,
            "active_calls": call_manager.active_count(),
            "personas_loaded": len(persona_cache.all_active()),
        }

    @app.get("/", tags=["health"])
    async def root():
        return {
            "service": "Voice Companion Platform",
            "version": "1.0.0",
            "docs": "/docs",
        }

    return app


app = create_app()

# Configure structured logging
structlog.configure(
    processors=[
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.stdlib.add_log_level,
        structlog.processors.StackInfoRenderer(),
        structlog.dev.ConsoleRenderer() if not settings.is_production else structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    logger_factory=structlog.PrintLoggerFactory(),
)
