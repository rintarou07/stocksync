"""Local order generators for live demos and concurrency demonstrations."""

from __future__ import annotations

import random
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

from src.database import Database
from src.inventory_engine import InventoryEngine, expand_order_lines
from src.schemas import InboundOrderItem, InboundOrderRequest


def simulate_single_order(
    engine: InventoryEngine,
    channel_code: str | None = None,
    external_sku: str | None = None,
    quantity: int = 1,
) -> Any:
    if quantity < 1:
        raise ValueError("quantity must be at least 1")
    mappings = engine.db.list_mappings(channel_code=channel_code)
    if external_sku:
        mappings = [mapping for mapping in mappings if mapping["external_sku"] == external_sku]
    candidate_keys = sorted({(row["channel_code"], row["external_sku"]) for row in mappings})
    candidates: list[tuple[str, str]] = []
    for candidate_channel, candidate_sku in candidate_keys:
        rows = [
            row
            for row in mappings
            if row["channel_code"] == candidate_channel and row["external_sku"] == candidate_sku
        ]
        conn = engine.db.connect()
        try:
            required, unmapped, _ = expand_order_lines(
                conn,
                candidate_channel,
                [InboundOrderItem(external_sku=candidate_sku, quantity=quantity)],
            )
        finally:
            conn.close()
        if not unmapped and all(
            (engine.db.get_sku(code) or {}).get("on_hand", 0) >= amount
            for code, amount in required.items()
        ) and rows:
            candidates.append((candidate_channel, candidate_sku))
    if not candidates:
        raise ValueError("No in-stock channel mapping is available")
    selected_channel, selected_sku = (
        random.choice(candidates) if not external_sku or not channel_code else (channel_code, external_sku)
    )
    order_id = f"SIM-{random.randint(0, 9999):04d}"
    request = InboundOrderRequest(
        channel_code=selected_channel,
        external_order_id=order_id,
        items=[InboundOrderItem(external_sku=selected_sku, quantity=quantity)],
    )
    return engine.process_order(request)


def simulate_race_condition(
    engine: InventoryEngine, sku_code: str = "WH-MUG-BLK"
) -> dict[str, Any]:
    sku = engine.db.get_sku(sku_code)
    if sku is None:
        raise KeyError(sku_code)
    initial_balance = int(sku["on_hand"])
    if initial_balance != 3:
        engine.adjust_stock(
            sku_code,
            3 - initial_balance,
            "MANUAL_AUDIT",
            "Race-condition demo setup",
        )

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    barrier = threading.Barrier(2)
    orders = [
        InboundOrderRequest(
            channel_code="shopify",
            external_order_id=f"RACE-SHP-{timestamp}",
            items=[InboundOrderItem(external_sku="SHP-MUG-BLK", quantity=2)],
        ),
        InboundOrderRequest(
            channel_code="etsy",
            external_order_id=f"RACE-ETSY-{timestamp}",
            items=[InboundOrderItem(external_sku="ETSY-CERAMIC-MUG-BLK", quantity=2)],
        ),
    ]

    def fire(request: InboundOrderRequest) -> Any:
        barrier.wait()
        return engine.process_order(request)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(fire, order) for order in orders]
        results = [future.result() for future in futures]
    final_on_hand = int((engine.db.get_sku(sku_code) or {}).get("on_hand", 0))
    return {
        "sku_code": sku_code,
        "initial_on_hand": 3,
        "requested_total": 4,
        "final_on_hand": final_on_hand,
        "oversell_prevented": final_on_hand >= 0
        and sorted(result.status for result in results)
        == ["BLOCKED_OVERSELL", "PROCESSED"],
        "results": results,
    }


def simulate_duplicate_webhook(engine: InventoryEngine) -> dict[str, Any]:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    request = InboundOrderRequest(
        channel_code="shopify",
        external_order_id=f"DUP-SHP-{timestamp}",
        items=[InboundOrderItem(external_sku="SHP-COASTER-OAK", quantity=1)],
    )
    before = int((engine.db.get_sku("WH-COASTER-OAK") or {}).get("on_hand", 0))
    first = engine.process_order(request)
    second = engine.process_order(request)
    after = int((engine.db.get_sku("WH-COASTER-OAK") or {}).get("on_hand", 0))
    return {
        "first": first,
        "second": second,
        "stock_deducted_once": before - after == 1
        and first.status == "PROCESSED"
        and second.status == "DUPLICATE_IGNORED",
    }


def simulate_reset_demo(db: Database) -> dict[str, Any]:
    db.seed_demo_data(force_reset=True)
    return {"ok": True, "message": "Demo catalog reset"}
