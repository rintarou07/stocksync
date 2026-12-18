from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from src.schemas import InboundOrderItem, InboundOrderRequest


def order(channel, order_id, external_sku, quantity=1):
    return InboundOrderRequest(
        channel_code=channel,
        external_order_id=order_id,
        items=[InboundOrderItem(external_sku=external_sku, quantity=quantity)],
    )


def test_single_order_deducts_and_logs_movement(engine, db):
    result = engine.process_order(order("shopify", "ORD-1", "SHP-MUG-BLK"))
    assert result.status == "PROCESSED"
    assert db.get_sku("WH-MUG-BLK")["on_hand"] == 2
    movement = db.list_movements(sku_code="WH-MUG-BLK", limit=1)[0]
    assert movement["delta"] == -1
    assert movement["balance_after"] == 2
    pushes = {row.channel_code: row for row in result.outbound_pushes}
    assert pushes["shopify"].published_qty == 0
    assert pushes["shopify"].channel_status == "BUFFER_PAUSED"
    assert pushes["etsy"].published_qty == 0
    assert pushes["etsy"].channel_status == "BUFFER_PAUSED"
    assert pushes["pos"].published_qty == 2
    assert pushes["pos"].channel_status == "LIVE"


def test_duplicate_idempotency_key_ignored(engine, db):
    request = order("shopify", "ORD-DUP-1", "SHP-MUG-BLK")
    first = engine.process_order(request)
    after_first = db.get_sku("WH-MUG-BLK")["on_hand"]
    second = engine.process_order(request)
    assert first.status == "PROCESSED"
    assert second.status == "DUPLICATE_IGNORED"
    assert db.get_sku("WH-MUG-BLK")["on_hand"] == after_first == 2


def test_same_order_id_different_channels_allowed(engine, db):
    shopify = engine.process_order(order("shopify", "ORD-100", "SHP-MUG-BLK"))
    etsy = engine.process_order(order("etsy", "ORD-100", "ETSY-CERAMIC-MUG-BLK"))
    assert shopify.status == "PROCESSED"
    assert etsy.status == "PROCESSED"
    assert shopify.idempotency_key != etsy.idempotency_key
    assert db.get_sku("WH-MUG-BLK")["on_hand"] == 1


def test_multi_unit_bundle_multiplier_deduction(engine, db):
    result = engine.process_order(order("etsy", "ORD-2PK", "ETSY-MUG-2PK"))
    assert result.status == "PROCESSED"
    assert result.deductions[0].deducted == 2
    assert db.get_sku("WH-MUG-BLK")["on_hand"] == 1


def test_multi_component_bundle_all_or_nothing_success(engine, db):
    result = engine.process_order(order("shopify", "ORD-DUO", "SHP-GIFT-DUO"))
    assert result.status == "PROCESSED"
    balances = {item["sku_code"]: item["on_hand"] for item in db.list_skus()}
    assert balances["WH-MUG-BLK"] == 2
    assert balances["WH-COASTER-OAK"] == 17
    assert len(result.deductions) == 2


def test_multi_component_bundle_all_or_nothing_rollback_on_shortfall(engine, db):
    movements_before = db.list_movements(sku_code="WH-MUG-BLK", limit=500)
    result = engine.process_order(order("shopify", "ORD-DUO-SHORT", "SHP-GIFT-DUO", 4))
    assert result.status == "BLOCKED_OVERSELL"
    assert db.get_sku("WH-MUG-BLK")["on_hand"] == 3
    assert db.get_sku("WH-COASTER-OAK")["on_hand"] == 18
    movements_after = db.list_movements(sku_code="WH-MUG-BLK", limit=500)
    assert len(movements_after) == len(movements_before)


def test_aggregated_multi_line_same_physical_sku_blocked(engine, db):
    request = InboundOrderRequest(
        channel_code="shopify",
        external_order_id="ORD-AGGREGATED",
        items=[
            InboundOrderItem(external_sku="SHP-MUG-BLK", quantity=2),
            InboundOrderItem(external_sku="SHP-GIFT-DUO", quantity=2),
        ],
    )
    result = engine.process_order(request)
    assert result.status == "BLOCKED_OVERSELL"
    assert db.get_sku("WH-MUG-BLK")["on_hand"] == 3
    assert db.get_sku("WH-COASTER-OAK")["on_hand"] == 18
    assert [item.model_dump() for item in result.shortfalls] == [
        {"sku_code": "WH-MUG-BLK", "required": 4, "available": 3}
    ]


def test_true_concurrent_race_condition_never_goes_negative(engine, db):
    barrier = threading.Barrier(5)

    def submit(index):
        barrier.wait()
        return engine.process_order(
            order("shopify", f"RACE-5-{index}", "SHP-MUG-BLK", quantity=2)
        )

    before = len(db.list_movements(sku_code="WH-MUG-BLK", limit=500))
    with ThreadPoolExecutor(max_workers=5) as executor:
        results = list(executor.map(submit, range(5)))
    statuses = [result.status for result in results]
    assert statuses.count("PROCESSED") == 1
    assert statuses.count("BLOCKED_OVERSELL") == 4
    assert db.get_sku("WH-MUG-BLK")["on_hand"] == 1
    after_movements = db.list_movements(sku_code="WH-MUG-BLK", limit=500)
    new_orders = [row for row in after_movements[: len(after_movements) - before] if row["reason"] == "ORDER_DEDUCT"]
    assert len(new_orders) == 1
