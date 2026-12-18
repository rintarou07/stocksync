from __future__ import annotations


def test_health_and_dashboard_seed_kpis(client):
    health = client.get("/api/health")
    dashboard = client.get("/api/dashboard")
    assert health.status_code == 200
    assert health.json()["active_skus"] == 6
    data = dashboard.json()
    assert dashboard.status_code == 200
    assert set(data) >= {"kpis", "channels", "inventory", "recent_events", "integrations_status"}
    assert data["kpis"]["total_on_hand"] == 52
    assert data["kpis"]["active_skus"] == 6
    assert data["kpis"]["channels_enabled"] == 3
    assert data["kpis"]["buffer_paused_listings"] == 2
    assert data["kpis"]["low_or_oos_skus"] == 4
    assert data["kpis"]["oversells_blocked"] == 1
    assert len(data["channels"]) == 3 and len(data["inventory"]) == 6
    assert len(data["recent_events"]) == 3


def test_create_update_and_inspect_sku_lifecycle(client):
    payload = {
        "sku_code": "WH-TRAY-ASH",
        "name": "Ashwood Serving Tray",
        "category": "Woodwork",
        "supplier_code": "SUP-WOOD",
        "on_hand": 12,
        "reorder_point": 5,
        "avg_daily_sales": 0.8,
        "unit_cost": "11.00",
        "retail_price": "36.00",
    }
    created = client.post("/api/inventory", json=payload)
    assert created.status_code == 201
    assert created.json()["sku_code"] == "WH-TRAY-ASH"
    assert client.post("/api/inventory", json=payload).status_code == 409
    updated = client.patch("/api/inventory/WH-TRAY-ASH", json={"name": "Ashwood Serving Tray Large"})
    assert updated.status_code == 200
    assert updated.json()["name"] == "Ashwood Serving Tray Large"
    mapping = client.post(
        "/api/mappings",
        json={"channel_code": "shopify", "external_sku": "SHP-TRAY-ASH", "sku_code": "WH-TRAY-ASH"},
    )
    assert mapping.status_code == 201
    adjusted = client.post(
        "/api/inventory/WH-TRAY-ASH/adjust",
        json={"delta": 5, "reason": "RESTOCK", "note": "PO received"},
    )
    assert adjusted.status_code == 200
    assert adjusted.json()["sku"]["on_hand"] == 17
    history = client.get("/api/inventory/WH-TRAY-ASH/history")
    assert history.status_code == 200
    assert history.json()["movements"]
    assert history.json()["mappings"][0]["external_sku"] == "SHP-TRAY-ASH"


def test_mapping_crud_and_duplicate_conflict(client):
    payload = {
        "channel_code": "shopify",
        "external_sku": "SHP-WINTER-BUNDLE",
        "sku_code": "WH-MUG-BLK",
        "multiplier": 2,
        "is_bundle": True,
        "notes": "Winter 2-mug bundle",
    }
    created = client.post("/api/mappings", json=payload)
    assert created.status_code == 201
    mapping_id = created.json()["id"]
    assert client.post("/api/mappings", json=payload).status_code == 409
    assert any(row["id"] == mapping_id for row in client.get("/api/mappings").json()["mappings"])
    deleted = client.delete(f"/api/mappings/{mapping_id}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "id": mapping_id}


def test_simulator_race_condition_and_duplicate_endpoints(client):
    race = client.post("/api/simulate/race-condition", json={"sku_code": "WH-MUG-BLK"})
    assert race.status_code == 200
    race_data = race.json()
    assert race_data["oversell_prevented"] is True
    assert race_data["final_on_hand"] == 1
    assert sorted(item["status"] for item in race_data["results"]) == ["BLOCKED_OVERSELL", "PROCESSED"]
    duplicate = client.post("/api/simulate/duplicate-webhook")
    assert duplicate.status_code == 200
    assert duplicate.json()["stock_deducted_once"] is True
    assert duplicate.json()["second"]["status"] == "DUPLICATE_IGNORED"


def test_settings_secret_redaction_and_preserve_on_patch(client):
    first = client.patch("/api/settings", json={"telegram_bot_token": "123456:ABCDEF9999"})
    assert first.status_code == 200
    assert first.json()["telegram_bot_token"] == "***9999"
    second = client.patch(
        "/api/settings", json={"telegram_bot_token": "***9999", "low_cover_days": 4}
    )
    assert second.status_code == 200
    stored = client.app.state.db.get_app_settings()
    assert stored["telegram_bot_token"] == "123456:ABCDEF9999"
    assert stored["low_cover_days"] == "4"


def test_root_serves_inventory_ui(client):
    response = client.get("/")
    assert response.status_code == 200
    html = response.text.lower()
    assert "stocksync" in html and "inventory matrix" in html
