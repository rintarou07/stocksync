"""Environment-backed application settings and secret helpers."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


def redact_secret(value: str) -> str:
    """Mask a secret string for safe UI display."""
    if not value:
        return ""
    if len(value) <= 4:
        return "***"
    return f"***{value[-4:]}"


def is_redacted(value: str | None) -> bool:
    return bool(value and value.startswith("***"))


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8001
    db_path: str = "./data/stocksync.db"
    auto_seed: bool = True
    shopify_webhook_secret: str = ""
    woocommerce_webhook_secret: str = ""
    shopify_shop_domain: str = ""
    shopify_access_token: str = ""
    google_service_account_path: str = "./config/service_account.json"
    google_spreadsheet_id: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    alert_cooldown_minutes: int = 30
    default_target_cover_days: int = 14
    default_low_cover_days: int = 5


def get_settings() -> Settings:
    """Load settings from the process environment and an optional local .env."""
    load_dotenv()
    return Settings(
        host=os.getenv("STOCKSYNC_HOST", "127.0.0.1"),
        port=int(os.getenv("STOCKSYNC_PORT", "8001")),
        db_path=os.getenv("STOCKSYNC_DB_PATH", "./data/stocksync.db"),
        auto_seed=_as_bool(os.getenv("STOCKSYNC_AUTO_SEED"), True),
        shopify_webhook_secret=os.getenv("SHOPIFY_WEBHOOK_SECRET", ""),
        woocommerce_webhook_secret=os.getenv("WOOCOMMERCE_WEBHOOK_SECRET", ""),
        shopify_shop_domain=os.getenv("SHOPIFY_SHOP_DOMAIN", ""),
        shopify_access_token=os.getenv("SHOPIFY_ACCESS_TOKEN", ""),
        google_service_account_path=os.getenv(
            "GOOGLE_SERVICE_ACCOUNT_PATH", "./config/service_account.json"
        ),
        google_spreadsheet_id=os.getenv("GOOGLE_SPREADSHEET_ID", ""),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
        alert_cooldown_minutes=int(os.getenv("ALERT_COOLDOWN_MINUTES", "30")),
        default_target_cover_days=int(os.getenv("DEFAULT_TARGET_COVER_DAYS", "14")),
        default_low_cover_days=int(os.getenv("DEFAULT_LOW_COVER_DAYS", "5")),
    )
