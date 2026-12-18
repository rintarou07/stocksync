"""Webhook signature validation and storefront payload normalization."""

from __future__ import annotations

import base64
import hashlib
import hmac
from typing import Any

from src.schemas import InboundOrderItem, InboundOrderRequest


def verify_hmac_base64(
    raw_body: bytes, signature_header: str | None, secret: str
) -> tuple[bool, bool]:
    """Return ``(is_valid, signature_verified)`` for a raw request body."""
    if not secret:
        return True, False
    if not signature_header:
        return False, False
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("utf-8")
    valid = hmac.compare_digest(expected, signature_header.strip())
    return valid, valid


def _storefront_items(line_items: Any) -> list[InboundOrderItem]:
    if not isinstance(line_items, list):
        raise ValueError("line_items must be a list")
    items: list[InboundOrderItem] = []
    for line in line_items:
        if not isinstance(line, dict):
            raise ValueError("Each line item must be an object")
        sku = line.get("sku")
        if sku is None or str(sku).strip() == "":
            continue
        items.append(
            InboundOrderItem(
                external_sku=str(sku), quantity=int(line["quantity"])
            )
        )
    if not items:
        raise ValueError("Order must contain at least one line item with a SKU")
    return items


def parse_shopify_order(payload: dict[str, Any]) -> InboundOrderRequest:
    external_order_id = payload.get("name") or payload.get("id")
    if external_order_id is None or str(external_order_id) == "":
        raise ValueError("Shopify order must include name or id")
    return InboundOrderRequest(
        channel_code="shopify",
        external_order_id=str(external_order_id),
        items=_storefront_items(payload.get("line_items")),
    )


def parse_woocommerce_order(
    payload: dict[str, Any], channel_code: str = "etsy"
) -> InboundOrderRequest:
    external_order_id = payload.get("number") or payload.get("id")
    if external_order_id is None or str(external_order_id) == "":
        raise ValueError("WooCommerce order must include number or id")
    return InboundOrderRequest(
        channel_code=channel_code,
        external_order_id=str(external_order_id),
        items=_storefront_items(payload.get("line_items")),
    )


def parse_pos_order(payload: dict[str, Any]) -> InboundOrderRequest:
    channel_code = payload.get("channel_code") or "pos"
    external_order_id = payload.get("external_order_id")
    items = payload.get("items")
    if external_order_id is None or str(external_order_id) == "":
        raise ValueError("Order must include external_order_id")
    return InboundOrderRequest(
        channel_code=str(channel_code),
        external_order_id=str(external_order_id),
        items=[InboundOrderItem.model_validate(item) for item in items],
    )


def parse_generic_order(payload: dict[str, Any]) -> InboundOrderRequest:
    channel_code = payload.get("channel_code")
    if not channel_code:
        raise ValueError("Order must include channel_code")
    request = parse_pos_order(payload)
    return request.model_copy(update={"channel_code": str(channel_code)})
