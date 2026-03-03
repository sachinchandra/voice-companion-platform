from typing import Optional
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application
    environment: str = "development"
    public_host: str = "localhost:8000"  # no protocol, e.g. abc123.ngrok.io
    secret_key: str = "change-me-in-production"

    # Database
    database_url: str = "postgresql+asyncpg://postgres:password@localhost:5432/voice_companion"

    # Telnyx
    telnyx_api_key: str = ""
    telnyx_public_key: str = ""  # ed25519 public key from Telnyx portal

    # Deepgram
    deepgram_api_key: str = ""

    # Anthropic
    anthropic_api_key: str = ""

    # ElevenLabs
    elevenlabs_api_key: str = ""

    # Stripe
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_basic_price_id: str = ""
    stripe_unlimited_price_id: str = ""

    # Admin JWT
    admin_jwt_secret: str = "change-me-in-production"
    admin_jwt_expire_hours: int = 24

    # Call limits
    max_call_duration_seconds: int = 3600       # 1 hour hard limit
    inactivity_timeout_seconds: int = 120       # 2 min silence → hangup
    context_window_max_messages: int = 40       # max LLM context messages

    @property
    def websocket_base_url(self) -> str:
        scheme = "wss" if self.environment == "production" else "wss"
        return f"{scheme}://{self.public_host}"

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


# Plan configuration — minutes_per_month=None means unlimited
PLAN_CONFIG: dict = {
    "free": {
        "minutes_per_month": 30,
        "stripe_price_id": None,
        "display_name": "Free",
        "price_cents": 0,
        "description": "30 minutes/month, 1 persona",
    },
    "basic": {
        "minutes_per_month": 300,
        "stripe_price_id": None,  # set at runtime from settings.stripe_basic_price_id
        "display_name": "Basic",
        "price_cents": 999,
        "description": "300 minutes/month, all personas",
    },
    "unlimited": {
        "minutes_per_month": None,
        "stripe_price_id": None,  # set at runtime from settings.stripe_unlimited_price_id
        "display_name": "Unlimited",
        "price_cents": 1999,
        "description": "Unlimited minutes, all personas",
    },
}


settings = Settings()

# Populate Stripe price IDs from settings at import time
PLAN_CONFIG["basic"]["stripe_price_id"] = settings.stripe_basic_price_id
PLAN_CONFIG["unlimited"]["stripe_price_id"] = settings.stripe_unlimited_price_id
