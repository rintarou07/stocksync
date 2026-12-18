"""SQLite persistence for StockSync."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from src.config import get_settings, is_redacted

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS suppliers (
    supplier_code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL DEFAULT '',
    lead_time_days INTEGER NOT NULL DEFAULT 7 CHECK (lead_time_days >= 0),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channels (
    channel_code TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    channel_type TEXT NOT NULL CHECK (channel_type IN ('online', 'marketplace', 'pos')),
    safety_buffer INTEGER NOT NULL DEFAULT 0 CHECK (safety_buffer >= 0),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS warehouse_skus (
    sku_code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'General',
    supplier_code TEXT REFERENCES suppliers(supplier_code) ON DELETE SET NULL,
    on_hand INTEGER NOT NULL DEFAULT 0 CHECK (on_hand >= 0),
    reorder_point INTEGER NOT NULL DEFAULT 5 CHECK (reorder_point >= 0),
    avg_daily_sales REAL NOT NULL DEFAULT 0.0 CHECK (avg_daily_sales >= 0.0),
    unit_cost TEXT NOT NULL DEFAULT '0.00',
    retail_price TEXT NOT NULL DEFAULT '0.00',
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_sku_mappings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_code TEXT NOT NULL REFERENCES channels(channel_code) ON DELETE CASCADE,
    external_sku TEXT NOT NULL,
    sku_code TEXT NOT NULL REFERENCES warehouse_skus(sku_code) ON DELETE CASCADE,
    multiplier INTEGER NOT NULL DEFAULT 1 CHECK (multiplier >= 1),
    is_bundle INTEGER NOT NULL DEFAULT 0 CHECK (is_bundle IN (0, 1)),
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE (channel_code, external_sku, sku_code)
);

CREATE TABLE IF NOT EXISTS sync_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    channel_code TEXT NOT NULL,
    external_order_id TEXT NOT NULL,
    event_type TEXT NOT NULL DEFAULT 'ORDER_CREATED',
    status TEXT NOT NULL CHECK (status IN ('PROCESSED', 'DUPLICATE_IGNORED', 'BLOCKED_OVERSELL', 'UNMAPPED_SKU')),
    signature_verified INTEGER NOT NULL DEFAULT 0 CHECK (signature_verified IN (0, 1)),
    items_json TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stock_movements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku_code TEXT NOT NULL REFERENCES warehouse_skus(sku_code) ON DELETE CASCADE,
    delta INTEGER NOT NULL,
    balance_after INTEGER NOT NULL CHECK (balance_after >= 0),
    reason TEXT NOT NULL CHECK (reason IN ('ORDER_DEDUCT', 'RESTOCK', 'DAMAGE_SHRINK', 'MANUAL_AUDIT', 'INITIAL_SEED')),
    channel_code TEXT,
    sync_event_id INTEGER REFERENCES sync_events(id) ON DELETE SET NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbound_pushes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku_code TEXT NOT NULL REFERENCES warehouse_skus(sku_code) ON DELETE CASCADE,
    channel_code TEXT NOT NULL REFERENCES channels(channel_code) ON DELETE CASCADE,
    published_qty INTEGER NOT NULL CHECK (published_qty >= 0),
    channel_status TEXT NOT NULL CHECK (channel_status IN ('LIVE', 'BUFFER_PAUSED', 'OUT_OF_STOCK', 'DISABLED')),
    mode TEXT NOT NULL DEFAULT 'simulated_local' CHECK (mode IN ('simulated_local', 'live_api')),
    status TEXT NOT NULL DEFAULT 'SYNCED' CHECK (status IN ('SYNCED', 'FAILED')),
    error_message TEXT NOT NULL DEFAULT '',
    trigger_event_id INTEGER REFERENCES sync_events(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alert_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku_code TEXT NOT NULL,
    alert_type TEXT NOT NULL CHECK (alert_type IN ('LOW_STOCK', 'BUFFER_PAUSED', 'OVERSELL_BLOCKED')),
    message TEXT NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0 CHECK (delivered IN (0, 1)),
    delivery_note TEXT NOT NULL DEFAULT '',
    sent_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mappings_lookup ON channel_sku_mappings (channel_code, external_sku);
CREATE INDEX IF NOT EXISTS idx_movements_sku_time ON stock_movements (sku_code, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_time ON sync_events (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_status ON sync_events (status);
CREATE INDEX IF NOT EXISTS idx_outbound_sku_time ON outbound_pushes (sku_code, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_cooldown ON alert_log (sku_code, alert_type, sent_at DESC);
"""

_SETTING_KEYS = {
    "shopify_webhook_secret",
    "woocommerce_webhook_secret",
    "shopify_shop_domain",
    "shopify_access_token",
    "google_spreadsheet_id",
    "telegram_bot_token",
    "telegram_chat_id",
    "alert_cooldown_minutes",
    "target_cover_days",
    "low_cover_days",
}
_SECRET_KEYS = {
    "shopify_webhook_secret",
    "woocommerce_webhook_secret",
    "shopify_access_token",
    "telegram_bot_token",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """Small sqlite3 persistence layer with one connection per operation."""

    def __init__(self, db_path: str | Path = "./data/stocksync.db") -> None:
        self.db_path = str(db_path)
        self.env_settings = get_settings()

    def connect(self) -> sqlite3.Connection:
        if self.db_path != ":memory:":
            Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.db_path,
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        return conn

    def init_db(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(_SCHEMA)
        finally:
            conn.close()
        self._initialize_settings()

    def _initialize_settings(self) -> None:
        settings = self.env_settings
        defaults = {
            "shopify_webhook_secret": settings.shopify_webhook_secret,
            "woocommerce_webhook_secret": settings.woocommerce_webhook_secret,
            "shopify_shop_domain": settings.shopify_shop_domain,
            "shopify_access_token": settings.shopify_access_token,
            "google_spreadsheet_id": settings.google_spreadsheet_id,
            "telegram_bot_token": settings.telegram_bot_token,
            "telegram_chat_id": settings.telegram_chat_id,
            "alert_cooldown_minutes": str(settings.alert_cooldown_minutes),
            "target_cover_days": str(settings.default_target_cover_days),
            "low_cover_days": str(settings.default_low_cover_days),
        }
        now = _now()
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                """INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                   WHERE app_settings.value = '' AND excluded.value != ''""",
                [(key, str(value), now) for key, value in defaults.items()],
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def seed_demo_data(self, force_reset: bool = False) -> None:
        """Insert the Hearth & Craft Goods sample catalog and history."""
        self.init_db()
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT COUNT(*) FROM warehouse_skus").fetchone()[0]
            if existing and not force_reset:
                conn.execute("COMMIT")
                return
            if force_reset:
                for table in (
                    "stock_movements",
                    "outbound_pushes",
                    "alert_log",
                    "sync_events",
                    "channel_sku_mappings",
                    "warehouse_skus",
                    "channels",
                    "suppliers",
                    "app_settings",
                ):
                    conn.execute(f"DELETE FROM {table}")

            now = datetime.now(timezone.utc)
            now_iso = now.isoformat()
            seed_time = (now - timedelta(days=4)).isoformat()
            history_time_1 = (now - timedelta(days=2, hours=2)).isoformat()
            history_time_2 = (now - timedelta(days=1, hours=5)).isoformat()
            restock_time_1 = (now - timedelta(hours=20)).isoformat()
            restock_time_2 = (now - timedelta(hours=8)).isoformat()

            conn.executemany(
                "INSERT INTO channels (channel_code, display_name, channel_type, safety_buffer, enabled, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("shopify", "Shopify Store", "online", 2, 1, now_iso),
                    ("etsy", "Etsy Marketplace", "marketplace", 2, 1, now_iso),
                    ("pos", "In-Store POS", "pos", 0, 1, now_iso),
                ],
            )
            conn.executemany(
                "INSERT INTO suppliers (supplier_code, name, email, lead_time_days, created_at) VALUES (?, ?, ?, ?, ?)",
                [
                    ("SUP-CLAY", "Pacific Kiln & Ceramic Supply", "orders@pacifickiln.example", 5, seed_time),
                    ("SUP-WOOD", "Northwood Mill & Textile Co.", "wholesale@northwoodmill.example", 7, seed_time),
                ],
            )

            # The four later ledger entries reconcile these recorded seed balances
            # to the exact current on-hand values in the domain dataset.
            sku_rows = [
                ("WH-MUG-BLK", "Matte Black Ceramic Mug (12oz)", "Ceramics", "SUP-CLAY", 3, 8, 1.5, "6.50", "24.00", 1, seed_time, now_iso),
                ("WH-COASTER-OAK", "Hand-Oiled White Oak Coaster Set", "Woodwork", "SUP-WOOD", 18, 6, 1.2, "4.20", "18.00", 1, seed_time, now_iso),
                ("WH-CANDLE-CEDAR", "Cedar & Bergamot Soy Candle (8oz)", "Apothecary", "SUP-WOOD", 2, 6, 1.4, "5.80", "26.00", 1, seed_time, now_iso),
                ("WH-VASE-CLAY", "Terracotta Ribbed Bud Vase", "Ceramics", "SUP-CLAY", 24, 8, 1.0, "8.00", "34.00", 1, seed_time, now_iso),
                ("WH-APRON-LINEN", "Washed Flax Linen Kitchen Apron", "Textiles", "SUP-WOOD", 5, 6, 1.1, "14.50", "48.00", 1, seed_time, now_iso),
                ("WH-POUR-KETTLE", "Gooseneck Matte Pour-Over Kettle", "Ceramics", "SUP-CLAY", 0, 4, 0.6, "22.00", "68.00", 1, seed_time, now_iso),
            ]
            conn.executemany(
                """INSERT INTO warehouse_skus
                   (sku_code, name, category, supplier_code, on_hand, reorder_point, avg_daily_sales,
                    unit_cost, retail_price, active, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                sku_rows,
            )

            mappings = [
                ("shopify", "SHP-MUG-BLK", "WH-MUG-BLK", 1, 0, "Single mug"),
                ("etsy", "ETSY-CERAMIC-MUG-BLK", "WH-MUG-BLK", 1, 0, "Etsy alias"),
                ("pos", "POS-101", "WH-MUG-BLK", 1, 0, "Barcode counter SKU"),
                ("shopify", "SHP-COASTER-OAK", "WH-COASTER-OAK", 1, 0, "Single coaster set"),
                ("etsy", "ETSY-OAK-COASTERS", "WH-COASTER-OAK", 1, 0, "Etsy alias"),
                ("pos", "POS-102", "WH-COASTER-OAK", 1, 0, "Barcode counter SKU"),
                ("shopify", "SHP-CANDLE-CDR", "WH-CANDLE-CEDAR", 1, 0, "Single candle"),
                ("etsy", "ETSY-SOY-CEDAR", "WH-CANDLE-CEDAR", 1, 0, "Etsy alias"),
                ("pos", "POS-103", "WH-CANDLE-CEDAR", 1, 0, "Barcode counter SKU"),
                ("shopify", "SHP-VASE-CLAY", "WH-VASE-CLAY", 1, 0, "Single vase"),
                ("etsy", "ETSY-TERRACOTTA-VASE", "WH-VASE-CLAY", 1, 0, "Etsy alias"),
                ("pos", "POS-104", "WH-VASE-CLAY", 1, 0, "Barcode counter SKU"),
                ("shopify", "SHP-APRON-FLAX", "WH-APRON-LINEN", 1, 0, "Single apron"),
                ("etsy", "ETSY-LINEN-APRON", "WH-APRON-LINEN", 1, 0, "Etsy alias"),
                ("pos", "POS-105", "WH-APRON-LINEN", 1, 0, "Barcode counter SKU"),
                ("shopify", "SHP-POUR-KETTLE", "WH-POUR-KETTLE", 1, 0, "Single kettle"),
                ("shopify", "SHP-GIFT-DUO", "WH-MUG-BLK", 1, 1, "Gift Duo Bundle (component 1/2)"),
                ("shopify", "SHP-GIFT-DUO", "WH-COASTER-OAK", 1, 1, "Gift Duo Bundle (component 2/2)"),
                ("etsy", "ETSY-MUG-2PK", "WH-MUG-BLK", 2, 1, "2-Pack Mug Bundle (deducts 2 units)"),
            ]
            conn.executemany(
                """INSERT INTO channel_sku_mappings
                   (channel_code, external_sku, sku_code, multiplier, is_bundle, notes, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [(*row, seed_time) for row in mappings],
            )

            # Initial seed balances, followed by the four recent movements that
            # bring them to the starting live stock counts.
            initial_balances = [
                ("WH-MUG-BLK", 4),
                ("WH-COASTER-OAK", 20),
                ("WH-CANDLE-CEDAR", 2),
                ("WH-VASE-CLAY", 22),
                ("WH-APRON-LINEN", 4),
                ("WH-POUR-KETTLE", 0),
            ]
            conn.executemany(
                """INSERT INTO stock_movements
                   (sku_code, delta, balance_after, reason, channel_code, sync_event_id, note, created_at)
                   VALUES (?, ?, ?, 'INITIAL_SEED', NULL, NULL, 'Initial demo inventory', ?)""",
                [(code, qty, qty, seed_time) for code, qty in initial_balances],
            )

            event_rows = [
                (
                    "shopify:HIST-SHP-001", "shopify", "HIST-SHP-001", "PROCESSED", 0,
                    json.dumps([{"external_sku": "SHP-MUG-BLK", "quantity": 1}]),
                    json.dumps({"seed_history": True}), history_time_1,
                ),
                (
                    "etsy:HIST-ETSY-001", "etsy", "HIST-ETSY-001", "PROCESSED", 0,
                    json.dumps([{"external_sku": "ETSY-OAK-COASTERS", "quantity": 2}]),
                    json.dumps({"seed_history": True}), history_time_2,
                ),
                (
                    "shopify:HIST-BLOCKED-001", "shopify", "HIST-BLOCKED-001", "BLOCKED_OVERSELL", 0,
                    json.dumps([{"external_sku": "SHP-POUR-KETTLE", "quantity": 1}]),
                    json.dumps({"shortfalls": [{"sku_code": "WH-POUR-KETTLE", "required": 1, "available": 0}]}), now_iso,
                ),
            ]
            event_ids: list[int] = []
            for row in event_rows:
                cur = conn.execute(
                    """INSERT INTO sync_events
                       (idempotency_key, channel_code, external_order_id, event_type, status,
                        signature_verified, items_json, details_json, created_at)
                       VALUES (?, ?, ?, 'ORDER_CREATED', ?, ?, ?, ?, ?)""",
                    row,
                )
                event_ids.append(int(cur.lastrowid))

            recent_movements = [
                ("WH-MUG-BLK", -1, 3, "ORDER_DEDUCT", "shopify", event_ids[0], "shopify order HIST-SHP-001", history_time_1),
                ("WH-COASTER-OAK", -2, 18, "ORDER_DEDUCT", "etsy", event_ids[1], "etsy order HIST-ETSY-001", history_time_2),
                ("WH-VASE-CLAY", 2, 24, "RESTOCK", None, None, "Recent supplier delivery", restock_time_1),
                ("WH-APRON-LINEN", 1, 5, "RESTOCK", None, None, "Recent supplier delivery", restock_time_2),
            ]
            conn.executemany(
                """INSERT INTO stock_movements
                   (sku_code, delta, balance_after, reason, channel_code, sync_event_id, note, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                recent_movements,
            )

            if force_reset:
                # Reset settings to the environment-backed defaults after the table wipe.
                settings = self.env_settings
                defaults = {
                    "shopify_webhook_secret": settings.shopify_webhook_secret,
                    "woocommerce_webhook_secret": settings.woocommerce_webhook_secret,
                    "shopify_shop_domain": settings.shopify_shop_domain,
                    "shopify_access_token": settings.shopify_access_token,
                    "google_spreadsheet_id": settings.google_spreadsheet_id,
                    "telegram_bot_token": settings.telegram_bot_token,
                    "telegram_chat_id": settings.telegram_chat_id,
                    "alert_cooldown_minutes": settings.alert_cooldown_minutes,
                    "target_cover_days": settings.default_target_cover_days,
                    "low_cover_days": settings.default_low_cover_days,
                }
                conn.executemany(
                    "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
                    [(key, str(value), now_iso) for key, value in defaults.items()],
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_skus(self, active_only: bool = True) -> list[dict[str, Any]]:
        sql = """SELECT w.*, s.name AS supplier_name
                 FROM warehouse_skus AS w
                 LEFT JOIN suppliers AS s ON s.supplier_code = w.supplier_code"""
        if active_only:
            sql += " WHERE w.active = 1"
        sql += " ORDER BY w.sku_code"
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(sql).fetchall()]

    def get_sku(self, sku_code: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT w.*, s.name AS supplier_name
                   FROM warehouse_skus AS w
                   LEFT JOIN suppliers AS s ON s.supplier_code = w.supplier_code
                   WHERE w.sku_code = ?""",
                (sku_code,),
            ).fetchone()
        return dict(row) if row else None

    def create_sku(self, values: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO warehouse_skus
                   (sku_code, name, category, supplier_code, on_hand, reorder_point, avg_daily_sales,
                    unit_cost, retail_price, active, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                (
                    values["sku_code"], values["name"], values.get("category", "General"),
                    values.get("supplier_code"), int(values.get("on_hand", 0)),
                    int(values.get("reorder_point", 5)), float(values.get("avg_daily_sales", 0.0)),
                    str(Decimal(str(values.get("unit_cost", "0.00"))).quantize(Decimal("0.01"))),
                    str(Decimal(str(values.get("retail_price", "0.00"))).quantize(Decimal("0.01"))),
                    now, now,
                ),
            )
        result = self.get_sku(values["sku_code"])
        assert result is not None
        return result

    def update_sku(self, sku_code: str, values: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "name", "category", "supplier_code", "reorder_point", "avg_daily_sales", "unit_cost", "retail_price"
        }
        updates = {key: value for key, value in values.items() if key in allowed and value is not None}
        if not updates:
            return self.get_sku(sku_code)
        for key in ("unit_cost", "retail_price"):
            if key in updates:
                updates[key] = str(Decimal(str(updates[key])).quantize(Decimal("0.01")))
        updates["updated_at"] = _now()
        assignments = ", ".join(f"{column} = ?" for column in updates)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE warehouse_skus SET {assignments} WHERE sku_code = ?",
                (*updates.values(), sku_code),
            )
        return self.get_sku(sku_code)

    def list_channels(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM channels ORDER BY channel_code").fetchall()
        return [{**dict(row), "enabled": bool(row["enabled"])} for row in rows]

    def get_channel(self, channel_code: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM channels WHERE channel_code = ?", (channel_code,)).fetchone()
        return {**dict(row), "enabled": bool(row["enabled"])} if row else None

    def update_channel(self, channel_code: str, values: dict[str, Any]) -> dict[str, Any] | None:
        updates: dict[str, Any] = {}
        if values.get("safety_buffer") is not None:
            updates["safety_buffer"] = int(values["safety_buffer"])
        if values.get("enabled") is not None:
            updates["enabled"] = int(bool(values["enabled"]))
        if updates:
            updates["updated_at"] = _now()
            assignments = ", ".join(f"{column} = ?" for column in updates)
            with self.connect() as conn:
                conn.execute(
                    f"UPDATE channels SET {assignments} WHERE channel_code = ?",
                    (*updates.values(), channel_code),
                )
        return self.get_channel(channel_code)

    def list_suppliers(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM suppliers ORDER BY name").fetchall()]

    def list_mappings(
        self, channel_code: str | None = None, sku_code: str | None = None
    ) -> list[dict[str, Any]]:
        sql = """SELECT m.*, w.name AS product_name, c.display_name AS channel_name
                 FROM channel_sku_mappings AS m
                 JOIN warehouse_skus AS w ON w.sku_code = m.sku_code
                 JOIN channels AS c ON c.channel_code = m.channel_code"""
        clauses: list[str] = []
        params: list[str] = []
        if channel_code is not None:
            clauses.append("m.channel_code = ?")
            params.append(channel_code)
        if sku_code is not None:
            clauses.append("m.sku_code = ?")
            params.append(sku_code)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY m.channel_code, m.external_sku, m.sku_code"
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def create_mapping(self, values: dict[str, Any]) -> dict[str, Any]:
        with self.connect() as conn:
            cur = conn.execute(
                """INSERT INTO channel_sku_mappings
                   (channel_code, external_sku, sku_code, multiplier, is_bundle, notes, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    values["channel_code"], values["external_sku"], values["sku_code"],
                    int(values.get("multiplier", 1)), int(bool(values.get("is_bundle", False))),
                    values.get("notes", ""), _now(),
                ),
            )
            mapping_id = cur.lastrowid
        return next(row for row in self.list_mappings() if row["id"] == mapping_id)

    def delete_mapping(self, mapping_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM channel_sku_mappings WHERE id = ?", (mapping_id,))
            return cur.rowcount > 0

    def get_app_settings(self) -> dict[str, str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
        return {row["key"]: row["value"] for row in rows}

    def update_app_settings(self, values: dict[str, Any]) -> dict[str, str]:
        unknown = set(values) - _SETTING_KEYS
        if unknown:
            raise ValueError(f"Unknown settings: {', '.join(sorted(unknown))}")
        now = _now()
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for key, value in values.items():
                if key in _SECRET_KEYS and is_redacted(value if isinstance(value, str) else None):
                    continue
                if value is None:
                    continue
                conn.execute(
                    """INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                    (key, str(value), now),
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return self.get_app_settings()

    def list_events(
        self, status: str | None = None, channel_code: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "ALL":
            clauses.append("status = ?")
            params.append(status)
        if channel_code:
            clauses.append("channel_code = ?")
            params.append(channel_code)
        sql = "SELECT * FROM sync_events"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._event_dict(row) for row in rows]

    @staticmethod
    def _event_dict(row: sqlite3.Row) -> dict[str, Any]:
        event = dict(row)
        event["signature_verified"] = bool(event["signature_verified"])
        try:
            event["items"] = json.loads(event.pop("items_json"))
        except (TypeError, json.JSONDecodeError):
            event["items"] = []
            event.pop("items_json", None)
        try:
            event["details"] = json.loads(event.pop("details_json"))
        except (TypeError, json.JSONDecodeError):
            event["details"] = {}
            event.pop("details_json", None)
        return event

    def get_event(self, event_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM sync_events WHERE id = ?", (event_id,)).fetchone()
        return self._event_dict(row) if row else None

    def list_movements(
        self, sku_code: str | None = None, event_id: int | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM stock_movements"
        clauses: list[str] = []
        params: list[Any] = []
        if sku_code:
            clauses.append("sku_code = ?")
            params.append(sku_code)
        if event_id is not None:
            clauses.append("sync_event_id = ?")
            params.append(event_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def list_outbound_pushes(
        self, sku_code: str | None = None, event_id: int | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM outbound_pushes"
        clauses: list[str] = []
        params: list[Any] = []
        if sku_code:
            clauses.append("sku_code = ?")
            params.append(sku_code)
        if event_id is not None:
            clauses.append("trigger_event_id = ?")
            params.append(event_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def log_outbound_push(self, values: dict[str, Any]) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """INSERT INTO outbound_pushes
                   (sku_code, channel_code, published_qty, channel_status, mode, status,
                    error_message, trigger_event_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    values["sku_code"], values["channel_code"], int(values["published_qty"]),
                    values["channel_status"], values.get("mode", "simulated_local"),
                    values.get("status", "SYNCED"), values.get("error_message", ""),
                    values.get("trigger_event_id"), values.get("created_at", _now()),
                ),
            )
            return int(cur.lastrowid)

    def recent_alert_exists(self, sku_code: str, alert_type: str, since: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM alert_log WHERE sku_code = ? AND alert_type = ? AND delivered = 1 AND sent_at >= ? LIMIT 1",
                (sku_code, alert_type, since),
            ).fetchone()
        return row is not None

    def log_alert(
        self, sku_code: str, alert_type: str, message: str, delivered: bool = False, delivery_note: str = ""
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """INSERT INTO alert_log
                   (sku_code, alert_type, message, delivered, delivery_note, sent_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (sku_code, alert_type, message, int(delivered), delivery_note, _now()),
            )
            return int(cur.lastrowid)

