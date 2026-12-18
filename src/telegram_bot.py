"""Telegram HTML alerts with per-SKU cooldown tracking."""

from __future__ import annotations

import html
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from src.database import Database

logger = logging.getLogger(__name__)


def format_inventory_alert(alert_type: str, payload: dict[str, Any]) -> str:
    sku = payload.get("sku", {})
    metrics = payload.get("metrics", {})
    sku_code = html.escape(str(sku.get("sku_code", "")))
    sku_name = html.escape(str(sku.get("name", "")))
    on_hand = int(sku.get("on_hand", metrics.get("on_hand", 0)))
    if alert_type == "OVERSELL_BLOCKED":
        channel = html.escape(str(payload.get("channel_code", "")))
        order = html.escape(str(payload.get("external_order_id", "")))
        required = int(payload.get("required", 0))
        available = int(payload.get("available", 0))
        return (
            "🚨 <b>OVERSELL BLOCKED — ORDER HELD</b>\n\n"
            f"📦 <b>Channel:</b> {channel} | <b>Order:</b> {order}\n"
            f"🏷 <b>SKU:</b> {sku_code} ({sku_name})\n"
            f"❌ <b>Requested:</b> {required} | <b>Available:</b> {available}\n"
            f"🛡 Warehouse stock safely held at <b>{available}</b> (zero negative inventory)."
        )
    if alert_type == "BUFFER_PAUSED":
        channels = metrics.get("channels", {})
        paused = [
            html.escape(code)
            for code, data in channels.items()
            if data.get("status") == "BUFFER_PAUSED"
        ]
        return (
            "🛡 <b>SAFETY BUFFER TRIGGERED</b>\n\n"
            f"🏷 <b>SKU:</b> {sku_code} — {sku_name}\n"
            f"📊 <b>Warehouse On-Hand:</b> {on_hand} units\n"
            f"⏸ <b>Paused Channels:</b> {', '.join(paused)} (published = 0)\n"
            f"🏪 <b>In-Store POS:</b> Still LIVE ({on_hand} units)"
        )
    if alert_type == "LOW_STOCK":
        doc = metrics.get("days_of_cover")
        doc_text = "N/A" if doc is None else f"{doc:.1f}"
        reorder_qty = int(metrics.get("suggested_reorder_qty", 0))
        cost = html.escape(str(metrics.get("reorder_est_cost", "0.00")))
        supplier = html.escape(str(sku.get("supplier_name") or ""))
        return (
            "⚠️ <b>LOW STOCK ALERT</b>\n\n"
            f"🏷 <b>SKU:</b> {sku_code} — {sku_name}\n"
            f"📊 <b>On-Hand:</b> {on_hand} units ({doc_text} days cover)\n"
            f"📝 <b>Suggested Restock:</b> {reorder_qty} units (Est. ${cost})\n"
            f"🏭 <b>Supplier:</b> {supplier}"
        )
    raise ValueError(f"Unsupported alert type: {alert_type}")


def _post_message(token: str, chat_id: str, text: str) -> tuple[bool, str]:
    try:
        response = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=10.0,
        )
        data: dict[str, Any] = {}
        try:
            parsed = response.json()
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = {}
        raw_status = getattr(response, "status_code", 200)
        status_code = raw_status if isinstance(raw_status, int) else 200
        if status_code >= 400 or not data.get("ok"):
            description = str(data.get("description") or "").strip()
            safe_desc = description[:160] if description and token not in description else ""
            if safe_desc:
                logger.warning("Telegram rejected message (%s)", safe_desc)
                return False, f"telegram_rejected: {safe_desc}"
            return False, "telegram_rejected"
        return True, "sent"
    except Exception as exc:
        # The request URL contains the bot token; log only the exception class.
        logger.warning("Telegram delivery failed (%s)", type(exc).__name__)
        return False, "delivery_failed"


def send_inventory_alert(
    db: Database, alert_type: str, payload: dict[str, Any]
) -> dict[str, Any]:
    settings = db.get_app_settings()
    token = settings.get("telegram_bot_token", "")
    chat_id = settings.get("telegram_chat_id", "")
    if not token or not chat_id:
        return {"ok": False, "skipped": True, "reason": "not_configured", "triggered": False}

    sku = payload.get("sku", {})
    sku_code = str(sku.get("sku_code", ""))
    cooldown_minutes = (
        1 if alert_type == "OVERSELL_BLOCKED" else int(settings.get("alert_cooldown_minutes", "30"))
    )
    since = (datetime.now(timezone.utc) - timedelta(minutes=cooldown_minutes)).isoformat()
    message = format_inventory_alert(alert_type, payload)
    if db.recent_alert_exists(sku_code, alert_type, since):
        db.log_alert(
            sku_code,
            alert_type,
            message,
            delivered=False,
            delivery_note="suppressed_by_cooldown=True",
        )
        return {"ok": True, "skipped": True, "reason": "cooldown", "triggered": False}

    delivered, note = _post_message(token, chat_id, message)
    db.log_alert(sku_code, alert_type, message, delivered=delivered, delivery_note=note)
    return {"ok": delivered, "skipped": False, "triggered": delivered}


def send_test_alert(db: Database) -> dict[str, Any]:
    settings = db.get_app_settings()
    token = settings.get("telegram_bot_token", "")
    chat_id = settings.get("telegram_chat_id", "")
    if not token or not chat_id:
        return {"ok": False, "skipped": True, "reason": "not_configured"}
    text = "✅ StockSync Connected — Multi-channel oversell & low-stock alerts are active."
    delivered, note = _post_message(token, chat_id, text)
    if delivered:
        return {"ok": True}
    detail = note.split("telegram_rejected: ", 1)[1] if note.startswith("telegram_rejected: ") else ""
    return {
        "ok": False,
        "skipped": False,
        "reason": "delivery_failed",
        **({"detail": detail} if detail else {}),
    }
