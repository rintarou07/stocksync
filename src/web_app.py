"""FastAPI application and the StockSync HTTP contract."""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from src.config import get_settings, redact_secret
from src.database import Database
from src.exporter import export_inventory_xlsx, export_ledger_csv, export_restock_po_xlsx
from src.google_sheets import sync_google_sheets
from src.google_sheets import pull_inventory_from_google_sheets
from src.importer import (
    bulk_upsert_inventory,
    export_import_template_csv,
    parse_csv_rows,
    parse_xlsx_rows,
)
from src.inventory_engine import InventoryEngine, compute_po_line_cost, compute_sku_metrics
from src.schemas import (
    ChannelUpdateRequest,
    InboundOrderRequest,
    MappingCreateRequest,
    SettingsUpdateRequest,
    SkuCreateRequest,
    SkuUpdateRequest,
    StockAdjustmentRequest,
)
from src.simulator import (
    simulate_duplicate_webhook,
    simulate_race_condition,
    simulate_reset_demo,
    simulate_single_order,
)
from src.telegram_bot import send_test_alert
from src.webhooks import (
    parse_generic_order,
    parse_pos_order,
    parse_shopify_order,
    parse_woocommerce_order,
    verify_hmac_base64,
)
from src.outbound_sync import push_stock_updates

logger = logging.getLogger(__name__)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_STATIC_DIR = _PROJECT_ROOT / "static"
_SECRET_KEYS = {
    "shopify_webhook_secret",
    "woocommerce_webhook_secret",
    "shopify_access_token",
    "telegram_bot_token",
}


def _integration_status(db: Database) -> dict[str, bool]:
    values = db.get_app_settings()
    settings = get_settings()
    return {
        "google_sheets_configured": bool(
            values.get("google_spreadsheet_id")
            and Path(settings.google_service_account_path).expanduser().is_file()
        ),
        "telegram_configured": bool(
            values.get("telegram_bot_token") and values.get("telegram_chat_id")
        ),
        "shopify_live_configured": bool(
            values.get("shopify_shop_domain") and values.get("shopify_access_token")
        ),
    }


def _inventory(db: Database) -> list[dict[str, Any]]:
    channels = db.list_channels()
    settings = db.get_app_settings()
    return [_api_inventory_metrics(row, channels, settings) for row in db.list_skus()]


def _api_inventory_metrics(
    sku_row: dict[str, Any],
    channels: list[dict[str, Any]],
    settings: dict[str, str],
) -> dict[str, Any]:
    metrics = compute_sku_metrics(sku_row, channels, settings)
    metrics["reorder_est_cost"] = f"{metrics['reorder_est_cost']:.2f}"
    return metrics


def _settings_payload(db: Database) -> dict[str, Any]:
    values = db.get_app_settings()
    result: dict[str, Any] = {
        "shopify_webhook_secret": redact_secret(values.get("shopify_webhook_secret", "")),
        "woocommerce_webhook_secret": redact_secret(values.get("woocommerce_webhook_secret", "")),
        "shopify_shop_domain": values.get("shopify_shop_domain", ""),
        "shopify_access_token": redact_secret(values.get("shopify_access_token", "")),
        "google_spreadsheet_id": values.get("google_spreadsheet_id", ""),
        "telegram_bot_token": redact_secret(values.get("telegram_bot_token", "")),
        "telegram_chat_id": values.get("telegram_chat_id", ""),
        "alert_cooldown_minutes": int(values.get("alert_cooldown_minutes", "30")),
        "target_cover_days": int(values.get("target_cover_days", "14")),
        "low_cover_days": int(values.get("low_cover_days", "5")),
        "integrations_status": _integration_status(db),
    }
    return result


def _order_response(result: Any) -> JSONResponse:
    status_code = 422 if result.status == "UNMAPPED_SKU" else 200
    return JSONResponse(status_code=status_code, content=jsonable_encoder(result))


def _decode_json(raw: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON request body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    return payload


def _parse_payload(parser: Any, payload: dict[str, Any], *args: Any) -> InboundOrderRequest:
    try:
        return parser(payload, *args)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="Invalid order payload") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _health(db: Database) -> dict[str, Any]:
    return {
        "status": "ok",
        "app": "StockSync",
        "db_ready": True,
        "active_skus": len(db.list_skus()),
        "channels_enabled": sum(1 for channel in db.list_channels() if channel["enabled"]),
    }


def _build_dashboard(db: Database) -> dict[str, Any]:
    inventory = _inventory(db)
    channels = db.list_channels()
    events = db.list_events(limit=15)
    total_on_hand = sum(row["on_hand"] for row in inventory)
    buffered = sum(
        1
        for row in inventory
        for channel in row["channels"].values()
        if channel["status"] == "BUFFER_PAUSED"
    )
    low_or_oos = sum(1 for row in inventory if row["health_status"] != "HEALTHY")
    counts: dict[str, int] = {status: 0 for status in ("PROCESSED", "BLOCKED_OVERSELL", "DUPLICATE_IGNORED")}
    with db.connect() as conn:
        for row in conn.execute("SELECT status, COUNT(*) AS count FROM sync_events GROUP BY status"):
            if row["status"] in counts:
                counts[row["status"]] = int(row["count"])
    return {
        "kpis": {
            "total_on_hand": total_on_hand,
            "active_skus": len(inventory),
            "channels_enabled": sum(1 for channel in channels if channel["enabled"]),
            "buffer_paused_listings": buffered,
            "low_or_oos_skus": low_or_oos,
            "oversells_blocked": counts["BLOCKED_OVERSELL"],
            "orders_processed": counts["PROCESSED"],
            "duplicates_ignored": counts["DUPLICATE_IGNORED"],
        },
        "channels": channels,
        "inventory": inventory,
        "recent_events": events,
        "integrations_status": _integration_status(db),
    }


def create_app(
    db_path: str | Path | None = None, auto_seed: bool | None = None
) -> FastAPI:
    settings = get_settings()
    resolved_path = str(db_path if db_path is not None else settings.db_path)
    should_seed = settings.auto_seed if auto_seed is None else auto_seed
    db = Database(resolved_path)
    db.init_db()
    if should_seed and not db.list_skus():
        db.seed_demo_data(force_reset=False)
    engine = InventoryEngine(db)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        db.init_db()
        if should_seed and not db.list_skus():
            db.seed_demo_data(force_reset=False)
        yield

    app = FastAPI(title="StockSync", lifespan=lifespan)
    app.state.db = db
    app.state.engine = engine

    if _STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def root() -> FileResponse:
        index_file = _STATIC_DIR / "index.html"
        if not index_file.is_file():
            raise HTTPException(status_code=404, detail="StockSync UI is not available")
        return FileResponse(index_file)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return _health(db)

    @app.get("/api/settings")
    def get_settings_route() -> dict[str, Any]:
        return _settings_payload(db)

    @app.patch("/api/settings")
    def patch_settings(payload: SettingsUpdateRequest) -> dict[str, Any]:
        try:
            db.update_app_settings(payload.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _settings_payload(db)

    @app.get("/api/dashboard")
    def dashboard() -> dict[str, Any]:
        return _build_dashboard(db)

    @app.get("/api/inventory")
    def list_inventory(
        search: str | None = None,
        health: str = "ALL",
        category: str | None = None,
    ) -> dict[str, Any]:
        allowed_health = {"ALL", "HEALTHY", "LOW_STOCK", "BUFFER_GUARD", "OUT_OF_STOCK"}
        if health not in allowed_health:
            raise HTTPException(status_code=422, detail="Invalid health filter")
        rows = _inventory(db)
        if search:
            needle = search.casefold()
            rows = [
                row
                for row in rows
                if needle in row["sku_code"].casefold() or needle in row["name"].casefold()
            ]
        if health != "ALL":
            rows = [row for row in rows if row["health_status"] == health]
        if category:
            rows = [row for row in rows if row["category"].casefold() == category.casefold()]
        return {"items": rows}

    @app.post("/api/inventory/import")
    async def import_inventory(file: UploadFile = File(...)) -> dict[str, Any]:
        filename = file.filename or ""
        extension = Path(filename).suffix.lower()
        if extension not in {".csv", ".xlsx"}:
            raise HTTPException(status_code=400, detail="Unsupported file extension; use .csv or .xlsx")
        raw_bytes = await file.read()
        if len(raw_bytes) > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Import file must be 5 MB or smaller")
        try:
            rows = parse_csv_rows(raw_bytes) if extension == ".csv" else parse_xlsx_rows(raw_bytes)
            result = bulk_upsert_inventory(
                db, rows, source_label="csv_upload" if extension == ".csv" else "xlsx_upload"
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "source": "csv_upload" if extension == ".csv" else "xlsx_upload",
            **result,
        }

    @app.post("/api/inventory", status_code=201)
    def create_inventory(payload: SkuCreateRequest) -> dict[str, Any]:
        if payload.supplier_code and not any(
            row["supplier_code"] == payload.supplier_code for row in db.list_suppliers()
        ):
            raise HTTPException(status_code=404, detail="Unknown supplier_code")
        try:
            created = db.create_sku(payload.model_dump())
        except sqlite3.IntegrityError as exc:
            if "warehouse_skus.sku_code" in str(exc):
                raise HTTPException(status_code=409, detail="sku_code already exists") from exc
            raise HTTPException(status_code=400, detail="Invalid SKU data") from exc
        return _api_inventory_metrics(created, db.list_channels(), db.get_app_settings())

    @app.patch("/api/inventory/{sku_code}")
    def update_inventory(sku_code: str, payload: SkuUpdateRequest) -> dict[str, Any]:
        if not db.get_sku(sku_code):
            raise HTTPException(status_code=404, detail="Unknown sku_code")
        values = payload.model_dump(exclude_unset=True)
        if "supplier_code" in values and values["supplier_code"] and not any(
            row["supplier_code"] == values["supplier_code"] for row in db.list_suppliers()
        ):
            raise HTTPException(status_code=404, detail="Unknown supplier_code")
        updated = db.update_sku(sku_code, values)
        return _api_inventory_metrics(updated or {}, db.list_channels(), db.get_app_settings())

    @app.post("/api/inventory/{sku_code}/adjust")
    def adjust_inventory(sku_code: str, payload: StockAdjustmentRequest) -> dict[str, Any]:
        try:
            result = engine.adjust_stock(
                sku_code, payload.delta, payload.reason, payload.note
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown sku_code") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "sku": _api_inventory_metrics(
                result["sku"], db.list_channels(), db.get_app_settings()
            ),
            "outbound_pushes": result["outbound_pushes"],
        }

    @app.get("/api/inventory/{sku_code}/history")
    def inventory_history(sku_code: str) -> dict[str, Any]:
        sku = db.get_sku(sku_code)
        if not sku:
            raise HTTPException(status_code=404, detail="Unknown sku_code")
        return {
            "sku": _api_inventory_metrics(sku, db.list_channels(), db.get_app_settings()),
            "movements": db.list_movements(sku_code=sku_code, limit=50),
            "outbound_pushes": db.list_outbound_pushes(sku_code=sku_code, limit=20),
            "mappings": db.list_mappings(sku_code=sku_code),
        }

    @app.get("/api/channels")
    def list_channels() -> dict[str, Any]:
        return {"channels": db.list_channels()}

    @app.patch("/api/channels/{channel_code}")
    def update_channel(channel_code: str, payload: ChannelUpdateRequest) -> dict[str, Any]:
        if not db.get_channel(channel_code):
            raise HTTPException(status_code=404, detail="Unknown channel_code")
        channel = db.update_channel(channel_code, payload.model_dump(exclude_unset=True))
        active_skus = db.list_skus()
        push_stock_updates(db, [sku["sku_code"] for sku in active_skus])
        return {"channel": channel, "recalculated_skus": len(active_skus)}

    @app.get("/api/suppliers")
    def list_suppliers() -> dict[str, Any]:
        return {"suppliers": db.list_suppliers()}

    @app.get("/api/mappings")
    def list_mappings(
        channel_code: str | None = None, sku_code: str | None = None
    ) -> dict[str, Any]:
        return {"mappings": db.list_mappings(channel_code=channel_code, sku_code=sku_code)}

    @app.post("/api/mappings", status_code=201)
    def create_mapping(payload: MappingCreateRequest) -> dict[str, Any]:
        if not db.get_channel(payload.channel_code):
            raise HTTPException(status_code=404, detail="Unknown channel_code")
        if not db.get_sku(payload.sku_code):
            raise HTTPException(status_code=404, detail="Unknown sku_code")
        try:
            return db.create_mapping(payload.model_dump())
        except sqlite3.IntegrityError as exc:
            if "UNIQUE constraint failed" in str(exc):
                raise HTTPException(status_code=409, detail="SKU mapping already exists") from exc
            raise HTTPException(status_code=400, detail="Invalid mapping data") from exc

    @app.delete("/api/mappings/{mapping_id}")
    def delete_mapping(mapping_id: int) -> dict[str, Any]:
        if not db.delete_mapping(mapping_id):
            raise HTTPException(status_code=404, detail="Unknown mapping_id")
        return {"deleted": True, "id": mapping_id}

    @app.post("/api/webhooks/shopify")
    async def shopify_webhook(request: Request) -> JSONResponse:
        raw = await request.body()
        payload = _decode_json(raw)
        secret = db.get_app_settings().get("shopify_webhook_secret", "")
        valid, checked = verify_hmac_base64(
            raw, request.headers.get("X-Shopify-Hmac-Sha256"), secret
        )
        if not valid:
            raise HTTPException(status_code=401, detail="Invalid webhook HMAC signature")
        order = _parse_payload(parse_shopify_order, payload).model_copy(
            update={"signature_verified": checked}
        )
        return _order_response(engine.process_order(order))

    @app.post("/api/webhooks/woocommerce")
    async def woocommerce_webhook(
        request: Request, channel_code: str = "etsy"
    ) -> JSONResponse:
        raw = await request.body()
        payload = _decode_json(raw)
        secret = db.get_app_settings().get("woocommerce_webhook_secret", "")
        valid, checked = verify_hmac_base64(
            raw, request.headers.get("X-WC-Webhook-Signature"), secret
        )
        if not valid:
            raise HTTPException(status_code=401, detail="Invalid webhook HMAC signature")
        order = _parse_payload(parse_woocommerce_order, payload, channel_code).model_copy(
            update={"signature_verified": checked}
        )
        return _order_response(engine.process_order(order))

    @app.post("/api/webhooks/pos")
    async def pos_webhook(request: Request) -> JSONResponse:
        payload = _decode_json(await request.body())
        order = _parse_payload(parse_pos_order, payload)
        return _order_response(engine.process_order(order))

    @app.post("/api/webhooks/generic")
    async def generic_webhook(request: Request) -> JSONResponse:
        payload = _decode_json(await request.body())
        order = _parse_payload(parse_generic_order, payload)
        return _order_response(engine.process_order(order))

    @app.get("/api/events")
    def list_events(
        status: str = "ALL", channel_code: str | None = None, limit: int = 50
    ) -> dict[str, Any]:
        allowed = {"ALL", "PROCESSED", "BLOCKED_OVERSELL", "DUPLICATE_IGNORED", "UNMAPPED_SKU"}
        if status not in allowed:
            raise HTTPException(status_code=422, detail="Invalid event status")
        return {"events": db.list_events(status=status, channel_code=channel_code, limit=limit)}

    @app.get("/api/events/{event_id}")
    def get_event(event_id: int) -> dict[str, Any]:
        event = db.get_event(event_id)
        if not event:
            raise HTTPException(status_code=404, detail="Unknown event_id")
        event["movements"] = db.list_movements(event_id=event_id, limit=500)
        event["outbound_pushes"] = db.list_outbound_pushes(event_id=event_id, limit=500)
        return event

    @app.post("/api/simulate/order")
    def simulate_order(payload: dict[str, Any] | None = Body(default=None)) -> JSONResponse:
        payload = payload or {}
        try:
            result = simulate_single_order(
                engine,
                channel_code=payload.get("channel_code"),
                external_sku=payload.get("external_sku"),
                quantity=int(payload.get("quantity", 1)),
            )
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _order_response(result)

    @app.post("/api/simulate/race-condition")
    def simulate_race(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        sku_code = (payload or {}).get("sku_code", "WH-MUG-BLK")
        try:
            result = simulate_race_condition(engine, sku_code=sku_code)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown sku_code") from exc
        return jsonable_encoder(result)

    @app.post("/api/simulate/duplicate-webhook")
    def simulate_duplicate() -> dict[str, Any]:
        return jsonable_encoder(simulate_duplicate_webhook(engine))

    @app.post("/api/simulate/reset-demo")
    def reset_demo() -> dict[str, Any]:
        return simulate_reset_demo(db)

    @app.get("/api/restock/suggestions")
    def restock_suggestions() -> dict[str, Any]:
        suppliers = {row["supplier_code"]: row for row in db.list_suppliers()}
        items: list[dict[str, Any]] = []
        grouped: dict[str, dict[str, Any]] = {}
        for row in _inventory(db):
            quantity = int(row["suggested_reorder_qty"])
            if quantity <= 0:
                continue
            sku = db.get_sku(row["sku_code"]) or {}
            supplier_code = sku.get("supplier_code") or ""
            supplier = suppliers.get(supplier_code, {})
            total = compute_po_line_cost(quantity, str(sku.get("unit_cost", "0.00")))
            item = {
                "sku_code": row["sku_code"],
                "name": row["name"],
                "supplier_code": supplier_code,
                "supplier_name": row.get("supplier_name"),
                "supplier_email": supplier.get("email", ""),
                "on_hand": row["on_hand"],
                "days_of_cover": row["days_of_cover"],
                "suggested_reorder_qty": quantity,
                "unit_cost": row["unit_cost"],
                "total_estimated_cost": f"{total:.2f}",
            }
            items.append(item)
            group = grouped.setdefault(
                supplier_code,
                {
                    "supplier_code": supplier_code,
                    "supplier_name": row.get("supplier_name"),
                    "supplier_email": supplier.get("email", ""),
                    "items": [],
                    "total_estimated_cost_decimal": Decimal("0.00"),
                },
            )
            group["items"].append(item)
            group["total_estimated_cost_decimal"] += total
        by_supplier = []
        for group in grouped.values():
            total = group.pop("total_estimated_cost_decimal")
            group["total_estimated_cost"] = f"{total:.2f}"
            by_supplier.append(group)
        return {"items": items, "by_supplier": by_supplier}

    @app.get("/api/export/inventory.xlsx")
    def export_inventory() -> Response:
        return Response(
            content=export_inventory_xlsx(db),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="stocksync_inventory.xlsx"'},
        )

    @app.get("/api/export/import-template.csv")
    def export_import_template() -> Response:
        return Response(
            content=export_import_template_csv(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="stocksync_import_template.csv"'},
        )

    @app.get("/api/export/restock-po.xlsx")
    def export_po() -> Response:
        return Response(
            content=export_restock_po_xlsx(db),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="stocksync_restock_po.xlsx"'},
        )

    @app.get("/api/export/ledger.csv")
    def export_ledger() -> Response:
        return Response(
            content=export_ledger_csv(db),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="stocksync_ledger.csv"'},
        )

    @app.post("/api/integrations/google-sheets/sync")
    def google_sheets_sync() -> dict[str, Any]:
        return sync_google_sheets(db)

    @app.post("/api/integrations/google-sheets/pull")
    def google_sheets_pull() -> dict[str, Any]:
        return pull_inventory_from_google_sheets(db)

    @app.post("/api/integrations/telegram/test")
    def telegram_test() -> dict[str, Any]:
        return send_test_alert(db)

    return app


app = create_app()
