"""Atomic order processing, inventory math, and audited adjustments."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable

from src.database import Database
from src.outbound_sync import compute_channel_stock, push_stock_updates
from src.schemas import InboundOrderItem, InboundOrderRequest, OrderProcessResult

logger = logging.getLogger(__name__)


def _value(item: InboundOrderItem | dict[str, Any], field: str) -> Any:
    if isinstance(item, dict):
        return item[field]
    return getattr(item, field)


def expand_order_lines(
    conn: sqlite3.Connection,
    channel_code: str,
    items: Iterable[InboundOrderItem | dict[str, Any]],
) -> tuple[dict[str, int], list[str], list[dict[str, Any]]]:
    """Expand aliases and bundles into aggregated physical SKU quantities."""
    required_by_sku: dict[str, int] = {}
    unmapped_skus: list[str] = []
    expanded_trace: list[dict[str, Any]] = []
    for item in items:
        external_sku = str(_value(item, "external_sku"))
        quantity = int(_value(item, "quantity"))
        rows = conn.execute(
            """SELECT sku_code, multiplier, is_bundle
               FROM channel_sku_mappings
               WHERE channel_code = ? AND external_sku = ?""",
            (channel_code, external_sku),
        ).fetchall()
        if not rows:
            unmapped_skus.append(external_sku)
            continue
        for row in rows:
            need = quantity * int(row["multiplier"])
            sku_code = row["sku_code"]
            required_by_sku[sku_code] = required_by_sku.get(sku_code, 0) + need
            expanded_trace.append(
                {
                    "external_sku": external_sku,
                    "ordered_qty": quantity,
                    "sku_code": sku_code,
                    "multiplier": int(row["multiplier"]),
                    "deduct_qty": need,
                    "is_bundle": bool(row["is_bundle"]),
                }
            )
    return required_by_sku, unmapped_skus, expanded_trace


def compute_days_of_cover(on_hand: int, avg_daily_sales: float) -> float | None:
    if avg_daily_sales <= 0:
        return None
    return round(on_hand / avg_daily_sales, 1)


def compute_suggested_reorder(
    on_hand: int,
    avg_daily_sales: float,
    reorder_point: int,
    target_cover_days: int = 14,
    low_cover_days: int = 5,
) -> int:
    days_of_cover = compute_days_of_cover(on_hand, avg_daily_sales)
    needs_restock = (on_hand <= reorder_point) or (
        days_of_cover is not None and days_of_cover <= low_cover_days
    )
    if not needs_restock:
        return 0
    if avg_daily_sales > 0:
        target_units = math.ceil(avg_daily_sales * target_cover_days)
    else:
        target_units = max(reorder_point * 2, 10)
    return max(0, target_units - on_hand)


def compute_po_line_cost(qty: int, unit_cost_str: str) -> Decimal:
    return (Decimal(str(qty)) * Decimal(unit_cost_str)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def compute_sku_metrics(
    sku_row: dict[str, Any] | sqlite3.Row, channels: list[dict[str, Any]], settings: dict[str, str] | None = None
) -> dict[str, Any]:
    sku = dict(sku_row)
    settings = settings or {}
    on_hand = int(sku["on_hand"])
    reorder_point = int(sku["reorder_point"])
    sales = float(sku["avg_daily_sales"])
    low_cover_days = int(settings.get("low_cover_days", "5"))
    target_cover_days = int(settings.get("target_cover_days", "14"))
    days_of_cover = compute_days_of_cover(on_hand, sales)
    listings: dict[str, dict[str, Any]] = {}
    max_buffer = 0
    for channel in channels:
        computed = compute_channel_stock(
            on_hand, int(channel["safety_buffer"]), bool(channel["enabled"])
        )
        listings[channel["channel_code"]] = {
            "published_qty": computed["published_qty"],
            "status": computed["channel_status"],
        }
        if channel["enabled"] and int(channel["safety_buffer"]) > 0:
            max_buffer = max(max_buffer, int(channel["safety_buffer"]))

    if on_hand == 0:
        health = "OUT_OF_STOCK"
    elif max_buffer and on_hand <= max_buffer:
        health = "BUFFER_GUARD"
    elif (days_of_cover is not None and days_of_cover <= low_cover_days) or on_hand <= reorder_point:
        health = "LOW_STOCK"
    else:
        health = "HEALTHY"

    suggested_qty = compute_suggested_reorder(
        on_hand, sales, reorder_point, target_cover_days, low_cover_days
    )
    unit_cost = Decimal(str(sku["unit_cost"])).quantize(Decimal("0.01"))
    return {
        "sku_code": sku["sku_code"],
        "name": sku["name"],
        "category": sku["category"],
        "supplier_code": sku.get("supplier_code"),
        "supplier_name": sku.get("supplier_name"),
        "on_hand": on_hand,
        "reorder_point": reorder_point,
        "avg_daily_sales": sales,
        "unit_cost": f"{Decimal(str(sku['unit_cost'])).quantize(Decimal('0.01')):.2f}",
        "retail_price": f"{Decimal(str(sku['retail_price'])).quantize(Decimal('0.01')):.2f}",
        "days_of_cover": days_of_cover,
        "health_status": health,
        "suggested_reorder_qty": suggested_qty,
        "reorder_est_cost": compute_po_line_cost(suggested_qty, str(unit_cost)),
        "channels": listings,
        "updated_at": sku["updated_at"],
    }


class InventoryEngine:
    def __init__(self, db: Database) -> None:
        self.db = db

    def process_order(self, req: InboundOrderRequest) -> OrderProcessResult:
        now_iso = datetime.now(timezone.utc).isoformat()
        idempotency_key = f"{req.channel_code}:{req.external_order_id}"
        conn = self.db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT id, status FROM sync_events WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing:
                replay_count = conn.execute(
                    "SELECT COUNT(*) FROM sync_events WHERE idempotency_key LIKE ?",
                    (f"{idempotency_key}#replay-%",),
                ).fetchone()[0]
                replay_key = f"{idempotency_key}#replay-{int(replay_count) + 1}"
                serialized_items = json.dumps(
                    [item.model_dump() for item in req.items], separators=(",", ":")
                )
                conn.execute(
                    """INSERT INTO sync_events
                       (idempotency_key, channel_code, external_order_id, event_type, status,
                        signature_verified, items_json, details_json, created_at)
                       VALUES (?, ?, ?, 'ORDER_CREATED', 'DUPLICATE_IGNORED', ?, ?, ?, ?)""",
                    (
                        replay_key,
                        req.channel_code,
                        req.external_order_id,
                        int(req.signature_verified),
                        serialized_items,
                        json.dumps(
                            {
                                "duplicate_of_event_id": int(existing["id"]),
                                "original_status": existing["status"],
                            }
                        ),
                        now_iso,
                    ),
                )
                conn.execute("COMMIT")
                return OrderProcessResult(
                    event_id=existing["id"],
                    idempotency_key=idempotency_key,
                    channel_code=req.channel_code,
                    external_order_id=req.external_order_id,
                    status="DUPLICATE_IGNORED",
                    signature_verified=req.signature_verified,
                    original_status=existing["status"],
                )

            required_by_sku, unmapped_skus, expanded_trace = expand_order_lines(
                conn, req.channel_code, req.items
            )
            serialized_items = json.dumps(
                [item.model_dump() for item in req.items], separators=(",", ":")
            )
            if unmapped_skus:
                cursor = conn.execute(
                    """INSERT INTO sync_events
                       (idempotency_key, channel_code, external_order_id, event_type, status,
                        signature_verified, items_json, details_json, created_at)
                       VALUES (?, ?, ?, 'ORDER_CREATED', 'UNMAPPED_SKU', ?, ?, ?, ?)""",
                    (
                        idempotency_key,
                        req.channel_code,
                        req.external_order_id,
                        int(req.signature_verified),
                        serialized_items,
                        json.dumps({"unmapped_skus": unmapped_skus}),
                        now_iso,
                    ),
                )
                conn.execute("COMMIT")
                return OrderProcessResult(
                    event_id=cursor.lastrowid,
                    idempotency_key=idempotency_key,
                    channel_code=req.channel_code,
                    external_order_id=req.external_order_id,
                    status="UNMAPPED_SKU",
                    signature_verified=req.signature_verified,
                    unmapped_skus=unmapped_skus,
                )

            current_balances: dict[str, int] = {}
            shortfalls: list[dict[str, Any]] = []
            for sku_code, required in required_by_sku.items():
                row = conn.execute(
                    "SELECT on_hand FROM warehouse_skus WHERE sku_code = ? AND active = 1",
                    (sku_code,),
                ).fetchone()
                available = int(row["on_hand"]) if row else 0
                current_balances[sku_code] = available
                if available < required:
                    shortfalls.append(
                        {"sku_code": sku_code, "required": required, "available": available}
                    )

            if shortfalls:
                cursor = conn.execute(
                    """INSERT INTO sync_events
                       (idempotency_key, channel_code, external_order_id, event_type, status,
                        signature_verified, items_json, details_json, created_at)
                       VALUES (?, ?, ?, 'ORDER_CREATED', 'BLOCKED_OVERSELL', ?, ?, ?, ?)""",
                    (
                        idempotency_key,
                        req.channel_code,
                        req.external_order_id,
                        int(req.signature_verified),
                        serialized_items,
                        json.dumps({"shortfalls": shortfalls, "expanded": expanded_trace}),
                        now_iso,
                    ),
                )
                conn.execute("COMMIT")
                event_id = int(cursor.lastrowid)
            else:
                cursor = conn.execute(
                    """INSERT INTO sync_events
                       (idempotency_key, channel_code, external_order_id, event_type, status,
                        signature_verified, items_json, details_json, created_at)
                       VALUES (?, ?, ?, 'ORDER_CREATED', 'PROCESSED', ?, ?, ?, ?)""",
                    (
                        idempotency_key,
                        req.channel_code,
                        req.external_order_id,
                        int(req.signature_verified),
                        serialized_items,
                        json.dumps({"expanded": expanded_trace}),
                        now_iso,
                    ),
                )
                event_id = int(cursor.lastrowid)
                deductions: list[dict[str, Any]] = []
                for sku_code, required in required_by_sku.items():
                    balance_before = current_balances[sku_code]
                    balance_after = balance_before - required
                    conn.execute(
                        "UPDATE warehouse_skus SET on_hand = ?, updated_at = ? WHERE sku_code = ?",
                        (balance_after, now_iso, sku_code),
                    )
                    conn.execute(
                        """INSERT INTO stock_movements
                           (sku_code, delta, balance_after, reason, channel_code, sync_event_id, note, created_at)
                           VALUES (?, ?, ?, 'ORDER_DEDUCT', ?, ?, ?, ?)""",
                        (
                            sku_code,
                            -required,
                            balance_after,
                            req.channel_code,
                            event_id,
                            f"{req.channel_code} order {req.external_order_id}",
                            now_iso,
                        ),
                    )
                    deductions.append(
                        {
                            "sku_code": sku_code,
                            "deducted": required,
                            "balance_before": balance_before,
                            "balance_after": balance_after,
                        }
                    )
                conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        if shortfalls:
            self._send_oversell_alert(req, shortfalls)
            return OrderProcessResult(
                event_id=event_id,
                idempotency_key=idempotency_key,
                channel_code=req.channel_code,
                external_order_id=req.external_order_id,
                status="BLOCKED_OVERSELL",
                signature_verified=req.signature_verified,
                shortfalls=shortfalls,
            )

        outbound = push_stock_updates(self.db, required_by_sku, trigger_event_id=event_id)
        alerts = self._check_post_change_alerts(
            set(required_by_sku), current_balances, event_id
        )
        return OrderProcessResult(
            event_id=event_id,
            idempotency_key=idempotency_key,
            channel_code=req.channel_code,
            external_order_id=req.external_order_id,
            status="PROCESSED",
            signature_verified=req.signature_verified,
            deductions=deductions,
            outbound_pushes=outbound,
            alerts_triggered=alerts,
        )

    def process_order_event(self, req: InboundOrderRequest) -> OrderProcessResult:
        return self.process_order(req)

    def adjust_stock(
        self, sku_code: str, delta: int, reason: str, note: str = ""
    ) -> dict[str, Any]:
        if not isinstance(delta, int):
            raise ValueError("delta must be an integer")
        if reason not in {"RESTOCK", "DAMAGE_SHRINK", "MANUAL_AUDIT"}:
            raise ValueError("Invalid stock movement reason")
        if delta == 0:
            raise ValueError("delta must not be zero")
        if reason == "RESTOCK" and delta < 0:
            raise ValueError("RESTOCK delta must be positive")
        if reason == "DAMAGE_SHRINK" and delta > 0:
            raise ValueError("DAMAGE_SHRINK delta must be negative")

        now_iso = datetime.now(timezone.utc).isoformat()
        conn = self.db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT on_hand FROM warehouse_skus WHERE sku_code = ? AND active = 1",
                (sku_code,),
            ).fetchone()
            if row is None:
                raise KeyError(sku_code)
            current = int(row["on_hand"])
            new_balance = current + delta
            if new_balance < 0:
                raise ValueError("Adjustment would result in negative stock")
            conn.execute(
                "UPDATE warehouse_skus SET on_hand = ?, updated_at = ? WHERE sku_code = ?",
                (new_balance, now_iso, sku_code),
            )
            conn.execute(
                """INSERT INTO stock_movements
                   (sku_code, delta, balance_after, reason, channel_code, sync_event_id, note, created_at)
                   VALUES (?, ?, ?, ?, NULL, NULL, ?, ?)""",
                (sku_code, delta, new_balance, reason, note, now_iso),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        outbound = push_stock_updates(self.db, [sku_code])
        alerts = self._check_post_change_alerts({sku_code}, {sku_code: current}, None)
        return {
            "sku": self.db.get_sku(sku_code),
            "outbound_pushes": outbound,
            "alerts_triggered": alerts,
        }

    def _check_post_change_alerts(
        self,
        sku_codes: set[str],
        balances_before: dict[str, int],
        trigger_event_id: int | None,
    ) -> list[str]:
        triggered: list[str] = []
        channels = self.db.list_channels()
        settings = self.db.get_app_settings()
        for sku_code in sku_codes:
            sku = self.db.get_sku(sku_code)
            if not sku:
                continue
            metrics = compute_sku_metrics(sku, channels, settings)
            before = balances_before.get(sku_code, int(sku["on_hand"]))
            new_balance = int(sku["on_hand"])
            max_online_buffer = max(
                (
                    int(channel["safety_buffer"])
                    for channel in channels
                    if channel["enabled"] and int(channel["safety_buffer"]) > 0
                ),
                default=0,
            )
            if before > max_online_buffer >= new_balance > 0:
                payload = {"sku": sku, "metrics": metrics, "trigger_event_id": trigger_event_id}
                if self._dispatch_alert("BUFFER_PAUSED", payload):
                    triggered.append("BUFFER_PAUSED")
            if (
                metrics["days_of_cover"] is not None
                and metrics["days_of_cover"] <= int(settings.get("low_cover_days", "5"))
            ) or new_balance <= int(sku["reorder_point"]):
                payload = {"sku": sku, "metrics": metrics, "trigger_event_id": trigger_event_id}
                if self._dispatch_alert("LOW_STOCK", payload):
                    triggered.append("LOW_STOCK")
        return sorted(set(triggered))

    def _send_oversell_alert(
        self, request: InboundOrderRequest, shortfalls: list[dict[str, Any]]
    ) -> None:
        for shortfall in shortfalls:
            sku = self.db.get_sku(shortfall["sku_code"])
            if sku:
                self._dispatch_alert(
                    "OVERSELL_BLOCKED",
                    {
                        "sku": sku,
                        "channel_code": request.channel_code,
                        "external_order_id": request.external_order_id,
                        "required": shortfall["required"],
                        "available": shortfall["available"],
                    },
                )

    def _dispatch_alert(self, alert_type: str, payload: dict[str, Any]) -> bool:
        """Format and deliver an inventory alert via Telegram."""
        try:
            from src.telegram_bot import send_inventory_alert

            result = send_inventory_alert(self.db, alert_type, payload)
            return bool(result.get("triggered", False))
        except ImportError:
            logger.debug("Telegram alert adapter is unavailable")
            return False

