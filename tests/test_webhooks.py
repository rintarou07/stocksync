from __future__ import annotations

import base64
import hashlib
import hmac
import json


def signed_body(payload, secret):
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    signature = base64.b64encode(
        hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    ).decode("utf-8")
    return body, signature


def test_shopify_hmac_valid_signature_accepted(client):
    client.patch("/api/settings", json={"shopify_webhook_secret": "my_secret_123"})
    payload = {"id": 1001, "name": "#1001", "line_items": [{"sku": "SHP-MUG-BLK", "quantity": 1}]}
    body, signature = signed_body(payload, "my_secret_123")
    response = client.post(
        "/api/webhooks/shopify",
        content=body,
        headers={"X-Shopify-Hmac-Sha256": signature, "Content-Type": "application/json"},
    )
    assert response.status_code == 200
    assert response.json()["signature_verified"] is True
    assert response.json()["status"] == "PROCESSED"


def test_shopify_hmac_invalid_signature_rejected_401(client):
    client.patch("/api/settings", json={"shopify_webhook_secret": "my_secret_123"})
    payload = {"id": 1002, "line_items": [{"sku": "SHP-MUG-BLK", "quantity": 1}]}
    body, _ = signed_body(payload, "wrong-secret")
    response = client.post(
        "/api/webhooks/shopify",
        content=body,
        headers={"X-Shopify-Hmac-Sha256": "invalid", "Content-Type": "application/json"},
    )
    assert response.status_code == 401
    assert client.app.state.db.get_sku("WH-MUG-BLK")["on_hand"] == 3


def test_shopify_hmac_missing_header_rejected_401(client):
    client.patch("/api/settings", json={"shopify_webhook_secret": "my_secret_123"})
    response = client.post(
        "/api/webhooks/shopify",
        json={"id": 1003, "line_items": [{"sku": "SHP-MUG-BLK", "quantity": 1}]},
    )
    assert response.status_code == 401
    assert client.app.state.db.get_sku("WH-MUG-BLK")["on_hand"] == 3


def test_shopify_unsigned_allowed_when_secret_blank(client):
    response = client.post(
        "/api/webhooks/shopify",
        json={"id": 1004, "line_items": [{"sku": "SHP-MUG-BLK", "quantity": 1}]},
    )
    assert response.status_code == 200
    assert response.json()["signature_verified"] is False
    assert response.json()["status"] == "PROCESSED"


def test_woocommerce_webhook_hmac_and_normalization(client):
    client.patch("/api/settings", json={"woocommerce_webhook_secret": "wc_secret"})
    payload = {
        "id": 5541,
        "number": "WC-5541",
        "line_items": [{"sku": "ETSY-CERAMIC-MUG-BLK", "quantity": 1}],
    }
    body, signature = signed_body(payload, "wc_secret")
    response = client.post(
        "/api/webhooks/woocommerce",
        content=body,
        headers={"X-WC-Webhook-Signature": signature, "Content-Type": "application/json"},
    )
    assert response.status_code == 200
    assert response.json()["signature_verified"] is True
    assert response.json()["channel_code"] == "etsy"
    assert response.json()["external_order_id"] == "WC-5541"


def test_unmapped_external_sku_returns_422_and_logs_event(client):
    response = client.post(
        "/api/webhooks/pos",
        json={
            "channel_code": "pos",
            "external_order_id": "POS-UNKNOWN-1",
            "items": [{"external_sku": "NO-SUCH-SKU", "quantity": 1}],
        },
    )
    assert response.status_code == 422
    assert response.json()["status"] == "UNMAPPED_SKU"
    events = client.app.state.db.list_events(status="UNMAPPED_SKU", limit=5)
    assert any(event["external_order_id"] == "POS-UNKNOWN-1" for event in events)
    assert client.app.state.db.get_sku("WH-MUG-BLK")["on_hand"] == 3
