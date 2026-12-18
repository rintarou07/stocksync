"""Channel availability calculation and outbound push logging."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterable

from src.database import Database

logger = logging.getLogger(__name__)


def compute_channel_stock(on_hand: int, safety_buffer: int, enabled: bool) -> dict[str, Any]:
    if not enabled:
        return {"published_qty": 0, "channel_status": "DISABLED"}
    if on_hand <= 0:
        return {"published_qty": 0, "channel_status": "OUT_OF_STOCK"}
    published = on_hand - safety_buffer
    if published <= 0:
        return {"published_qty": 0, "channel_status": "BUFFER_PAUSED"}
    return {"published_qty": published, "channel_status": "LIVE"}


def push_stock_updates(
    db: Database, sku_codes: Iterable[str], trigger_event_id: int | None = None
) -> list[dict[str, Any]]:
    """Recompute and log stock availability for every enabled channel."""
    settings = db.get_app_settings()
    channels = db.list_channels()
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sku_code in sku_codes:
        if sku_code in seen:
            continue
        seen.add(sku_code)
        sku = db.get_sku(sku_code)
        if sku is None or not sku.get("active", 1):
            continue
        for channel in channels:
            computed = compute_channel_stock(
                int(sku["on_hand"]),
                int(channel["safety_buffer"]),
                bool(channel["enabled"]),
            )
            if not channel["enabled"]:
                continue
            mode = "simulated_local"
            status = "SYNCED"
            error_message = ""
            # Storefront inventory-item/location IDs are configured per merchant;
            # default to local push logging until live channel credentials are bound.
            try:
                db.log_outbound_push(
                    {
                        "sku_code": sku_code,
                        "channel_code": channel["channel_code"],
                        "published_qty": computed["published_qty"],
                        "channel_status": computed["channel_status"],
                        "mode": mode,
                        "status": status,
                        "error_message": error_message,
                        "trigger_event_id": trigger_event_id,
                    }
                )
            except Exception as exc:
                logger.exception("Could not record outbound stock update")
                status = "FAILED"
                error_message = str(exc)
            results.append(
                {
                    "sku_code": sku_code,
                    "channel_code": channel["channel_code"],
                    "published_qty": computed["published_qty"],
                    "channel_status": computed["channel_status"],
                    "status": status,
                    "mode": mode,
                    "error_message": error_message,
                }
            )
    return results
