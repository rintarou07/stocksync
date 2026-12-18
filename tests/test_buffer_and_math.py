from __future__ import annotations

from decimal import Decimal

import pytest

from src.inventory_engine import (
    compute_days_of_cover,
    compute_po_line_cost,
    compute_sku_metrics,
    compute_suggested_reorder,
)
from src.outbound_sync import compute_channel_stock


def test_channel_safety_buffer_published_qty_states():
    assert compute_channel_stock(10, 2, True) == {"published_qty": 8, "channel_status": "LIVE"}
    assert compute_channel_stock(2, 2, True) == {"published_qty": 0, "channel_status": "BUFFER_PAUSED"}
    assert compute_channel_stock(2, 0, True) == {"published_qty": 2, "channel_status": "LIVE"}
    assert compute_channel_stock(0, 0, True) == {"published_qty": 0, "channel_status": "OUT_OF_STOCK"}
    assert compute_channel_stock(10, 2, False) == {"published_qty": 0, "channel_status": "DISABLED"}


def test_sku_health_classification_priority(db):
    channels = db.list_channels()
    settings = db.get_app_settings()
    health = {
        sku_code: compute_sku_metrics(db.get_sku(sku_code), channels, settings)["health_status"]
        for sku_code in ("WH-POUR-KETTLE", "WH-CANDLE-CEDAR", "WH-MUG-BLK", "WH-VASE-CLAY")
    }
    assert health == {
        "WH-POUR-KETTLE": "OUT_OF_STOCK",
        "WH-CANDLE-CEDAR": "BUFFER_GUARD",
        "WH-MUG-BLK": "LOW_STOCK",
        "WH-VASE-CLAY": "HEALTHY",
    }


def test_days_of_cover_zero_velocity_returns_none():
    assert compute_days_of_cover(10, 0.0) is None


def test_suggested_reorder_qty_and_decimal_po_cost(db):
    sku = db.get_sku("WH-MUG-BLK")
    assert compute_suggested_reorder(3, 1.5, 8, target_cover_days=14, low_cover_days=5) == 18
    metric = compute_sku_metrics(sku, db.list_channels(), db.get_app_settings())
    assert metric["suggested_reorder_qty"] == 18
    assert metric["reorder_est_cost"] == Decimal("117.00")
    assert compute_po_line_cost(18, "6.50") == Decimal("117.00")


def test_healthy_sku_suggested_reorder_is_zero(db):
    sku = db.get_sku("WH-VASE-CLAY")
    assert compute_suggested_reorder(24, 1.0, 8, target_cover_days=14, low_cover_days=5) == 0
    assert compute_sku_metrics(sku, db.list_channels(), db.get_app_settings())["suggested_reorder_qty"] == 0


def test_manual_stock_adjustment_restock_and_reject_negative(engine, db):
    result = engine.adjust_stock("WH-POUR-KETTLE", 10, "RESTOCK", "PO received")
    assert db.get_sku("WH-POUR-KETTLE")["on_hand"] == 10
    assert result["sku"]["on_hand"] == 10
    assert all(row["channel_status"] == "LIVE" for row in result["outbound_pushes"])
    movement = db.list_movements(sku_code="WH-POUR-KETTLE", limit=1)[0]
    assert movement["delta"] == 10 and movement["reason"] == "RESTOCK"
    with pytest.raises(ValueError):
        engine.adjust_stock("WH-POUR-KETTLE", -15, "DAMAGE_SHRINK", "Broken units")
    assert db.get_sku("WH-POUR-KETTLE")["on_hand"] == 10


def test_channel_buffer_update_recalculates_all_skus(client):
    response = client.patch("/api/channels/shopify", json={"safety_buffer": 5})
    assert response.status_code == 200
    assert response.json()["recalculated_skus"] == 6
    assert client.app.state.db.get_channel("shopify")["safety_buffer"] == 5
    row = next(
        item for item in client.get("/api/inventory").json()["items"]
        if item["sku_code"] == "WH-APRON-LINEN"
    )
    assert row["channels"]["shopify"] == {"published_qty": 0, "status": "BUFFER_PAUSED"}
    pushes = client.app.state.db.list_outbound_pushes(sku_code="WH-APRON-LINEN", limit=3)
    assert len(pushes) == 3
