"""Pydantic request and response models for the StockSync API."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator


class InboundOrderItem(BaseModel):
    external_sku: str = Field(min_length=1)
    quantity: StrictInt = Field(ge=1)


class InboundOrderRequest(BaseModel):
    channel_code: str = Field(min_length=1)
    external_order_id: str = Field(min_length=1)
    items: list[InboundOrderItem] = Field(min_length=1)
    signature_verified: bool = False


class DeductionResult(BaseModel):
    sku_code: str
    deducted: StrictInt
    balance_before: StrictInt
    balance_after: StrictInt


class ShortfallResult(BaseModel):
    sku_code: str
    required: StrictInt
    available: StrictInt


class OutboundPushResult(BaseModel):
    sku_code: str
    channel_code: str
    published_qty: StrictInt
    channel_status: Literal["LIVE", "BUFFER_PAUSED", "OUT_OF_STOCK", "DISABLED"]
    status: Literal["SYNCED", "FAILED"] = "SYNCED"


class OrderProcessResult(BaseModel):
    event_id: int | None = None
    idempotency_key: str
    channel_code: str
    external_order_id: str
    status: Literal[
        "PROCESSED", "DUPLICATE_IGNORED", "BLOCKED_OVERSELL", "UNMAPPED_SKU"
    ]
    signature_verified: bool = False
    original_status: str | None = None
    deductions: list[DeductionResult] = Field(default_factory=list)
    shortfalls: list[ShortfallResult] = Field(default_factory=list)
    unmapped_skus: list[str] = Field(default_factory=list)
    outbound_pushes: list[OutboundPushResult] = Field(default_factory=list)
    alerts_triggered: list[str] = Field(default_factory=list)


class SkuCreateRequest(BaseModel):
    sku_code: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: str = "General"
    supplier_code: str | None = None
    on_hand: StrictInt = Field(ge=0)
    reorder_point: StrictInt = Field(default=5, ge=0)
    avg_daily_sales: float = Field(default=0.0, ge=0.0)
    unit_cost: Decimal = Decimal("0.00")
    retail_price: Decimal = Decimal("0.00")

    @field_validator("unit_cost", "retail_price")
    @classmethod
    def nonnegative_money(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value < 0:
            raise ValueError("currency values must be finite and non-negative")
        return value.quantize(Decimal("0.01"))


class SkuUpdateRequest(BaseModel):
    name: str | None = None
    category: str | None = None
    supplier_code: str | None = None
    reorder_point: StrictInt | None = Field(default=None, ge=0)
    avg_daily_sales: float | None = Field(default=None, ge=0.0)
    unit_cost: Decimal | None = None
    retail_price: Decimal | None = None

    @field_validator("unit_cost", "retail_price")
    @classmethod
    def nonnegative_optional_money(cls, value: Decimal | None) -> Decimal | None:
        if value is None:
            return value
        if not value.is_finite() or value < 0:
            raise ValueError("currency values must be finite and non-negative")
        return value.quantize(Decimal("0.01"))


class StockAdjustmentRequest(BaseModel):
    delta: StrictInt
    reason: Literal["RESTOCK", "DAMAGE_SHRINK", "MANUAL_AUDIT"]
    note: str = ""


class ChannelUpdateRequest(BaseModel):
    safety_buffer: StrictInt | None = Field(default=None, ge=0)
    enabled: bool | None = None


class MappingCreateRequest(BaseModel):
    channel_code: str = Field(min_length=1)
    external_sku: str = Field(min_length=1)
    sku_code: str = Field(min_length=1)
    multiplier: StrictInt = Field(default=1, ge=1)
    is_bundle: bool = False
    notes: str = ""


class SettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shopify_webhook_secret: str | None = None
    woocommerce_webhook_secret: str | None = None
    shopify_shop_domain: str | None = None
    shopify_access_token: str | None = None
    google_spreadsheet_id: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    alert_cooldown_minutes: StrictInt | None = Field(default=None, ge=0)
    target_cover_days: StrictInt | None = Field(default=None, ge=1)
    low_cover_days: StrictInt | None = Field(default=None, ge=0)


class ChannelInfo(BaseModel):
    channel_code: str
    display_name: str
    channel_type: str
    safety_buffer: StrictInt
    enabled: bool


class ChannelListing(BaseModel):
    published_qty: StrictInt
    status: Literal["LIVE", "BUFFER_PAUSED", "OUT_OF_STOCK", "DISABLED"]


class InventorySku(BaseModel):
    sku_code: str
    name: str
    category: str
    supplier_code: str | None
    supplier_name: str | None = None
    on_hand: StrictInt
    reorder_point: StrictInt
    avg_daily_sales: float
    unit_cost: str
    retail_price: str
    days_of_cover: float | None
    health_status: Literal["HEALTHY", "LOW_STOCK", "BUFFER_GUARD", "OUT_OF_STOCK"]
    suggested_reorder_qty: StrictInt
    reorder_est_cost: str
    channels: dict[str, ChannelListing]
    updated_at: str


class DashboardKpis(BaseModel):
    total_on_hand: StrictInt
    active_skus: StrictInt
    channels_enabled: StrictInt
    buffer_paused_listings: StrictInt
    low_or_oos_skus: StrictInt
    oversells_blocked: StrictInt
    orders_processed: StrictInt
    duplicates_ignored: StrictInt


class DashboardResponse(BaseModel):
    kpis: DashboardKpis
    channels: list[ChannelInfo]
    inventory: list[InventorySku]
    recent_events: list[dict[str, Any]]
    integrations_status: dict[str, bool]


class HealthResponse(BaseModel):
    status: Literal["ok"]
    app: Literal["StockSync"]
    db_ready: bool
    active_skus: StrictInt
    channels_enabled: StrictInt
