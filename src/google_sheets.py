"""Idempotent two-tab Google Sheets synchronization."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from src.config import get_settings
from src.database import Database
from src.exporter import _metrics
from src.importer import bulk_upsert_inventory

logger = logging.getLogger(__name__)
_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


def _transient_google_error(error: BaseException) -> bool:
    if not isinstance(error, HttpError):
        return False
    status = getattr(error.resp, "status", None)
    return status == 429 or (status is not None and 500 <= status <= 599)


def _inventory_values(db: Database) -> list[list[Any]]:
    values: list[list[Any]] = [[
        "SKU_Code", "Product_Name", "Category", "Supplier", "On_Hand", "Shopify_Qty",
        "Etsy_Qty", "POS_Qty", "Days_of_Cover", "Health_Status", "Unit_Cost", "Retail_Price",
    ]]
    for row in _metrics(db):
        values.append(
            [
                row["sku_code"], row["name"], row["category"], row.get("supplier_name") or "",
                row["on_hand"], row["channels"].get("shopify", {}).get("published_qty", 0),
                row["channels"].get("etsy", {}).get("published_qty", 0),
                row["channels"].get("pos", {}).get("published_qty", 0), row["days_of_cover"],
                row["health_status"], row["unit_cost"], row["retail_price"],
            ]
        )
    return values


def _ledger_values(db: Database) -> list[list[Any]]:
    values: list[list[Any]] = [[
        "Timestamp_UTC", "SKU_Code", "Delta", "Balance_After", "Reason", "Channel", "Note"
    ]]
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT created_at, sku_code, delta, balance_after, reason, channel_code, note "
            "FROM stock_movements ORDER BY created_at, id"
        ).fetchall()
    values.extend([list(row) for row in rows])
    return values


@retry(
    retry=retry_if_exception(_transient_google_error),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    reraise=True,
)
def _write_sheet_values(service: Any, spreadsheet_id: str, inventory: list[list[Any]], ledger: list[list[Any]]) -> None:
    metadata = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    existing_titles = {
        sheet["properties"]["title"] for sheet in metadata.get("sheets", [])
    }
    requests = [
        {"addSheet": {"properties": {"title": title}}}
        for title in ("Inventory_Master", "Movement_Ledger")
        if title not in existing_titles
    ]
    if requests:
        service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id, body={"requests": requests}
        ).execute()
    service.spreadsheets().values().batchClear(
        spreadsheetId=spreadsheet_id,
        body={"ranges": ["Inventory_Master!A:Z", "Movement_Ledger!A:Z"]},
    ).execute()
    service.spreadsheets().values().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={
            "valueInputOption": "RAW",
            "data": [
                {"range": "Inventory_Master!A1", "majorDimension": "ROWS", "values": inventory},
                {"range": "Movement_Ledger!A1", "majorDimension": "ROWS", "values": ledger},
            ],
        },
    ).execute()


def _classify_google_error(exc: BaseException) -> str:
    if isinstance(exc, HttpError):
        status = getattr(exc.resp, "status", None)
        if status == 403:
            return "permission_denied"
        if status == 404:
            return "spreadsheet_not_found"
        if status == 429:
            return "rate_limited"
    return "sync_failed"


def sync_google_sheets(db: Database) -> dict[str, Any]:
    settings = db.get_app_settings()
    spreadsheet_id = settings.get("google_spreadsheet_id", "")
    env_settings = get_settings()
    credential_path = Path(env_settings.google_service_account_path).expanduser()
    if not spreadsheet_id or not credential_path.is_file():
        return {"ok": False, "skipped": True, "reason": "not_configured"}
    try:
        credentials = service_account.Credentials.from_service_account_file(
            str(credential_path), scopes=_SCOPES
        )
        credentials.refresh(Request())
        service = build("sheets", "v4", credentials=credentials, cache_discovery=False)
        inventory = _inventory_values(db)
        ledger = _ledger_values(db)
        _write_sheet_values(service, spreadsheet_id, inventory, ledger)
        return {
            "ok": True,
            "skipped": False,
            "inventory_rows": len(inventory) - 1,
            "ledger_rows": len(ledger) - 1,
            "spreadsheet_id": spreadsheet_id,
        }
    except Exception as exc:
        # Never log the credential contents, spreadsheet request body, or auth URL.
        logger.error("Google Sheets sync failed (%s)", type(exc).__name__)
        return {"ok": False, "skipped": False, "reason": _classify_google_error(exc)}


def pull_inventory_from_google_sheets(db: Database) -> dict[str, Any]:
    """Pull Inventory_Master rows and apply them through the shared bulk importer."""
    settings = db.get_app_settings()
    spreadsheet_id = settings.get("google_spreadsheet_id", "")
    env_settings = get_settings()
    credential_path = Path(env_settings.google_service_account_path).expanduser()
    if not spreadsheet_id or not credential_path.is_file():
        return {"ok": False, "skipped": True, "reason": "not_configured"}
    try:
        credentials = service_account.Credentials.from_service_account_file(
            str(credential_path), scopes=_SCOPES
        )
        credentials.refresh(Request())
        service = build("sheets", "v4", credentials=credentials, cache_discovery=False)
        result = (
            service.spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range="Inventory_Master!A1:Z")
            .execute()
        )
        values = result.get("values", [])
        if not values:
            rows: list[dict[str, Any]] = []
        else:
            headers = values[0]
            rows = [
                {
                    **{str(header): row[index] if index < len(row) else "" for index, header in enumerate(headers)},
                    "_row_number": row_number,
                }
                for row_number, row in enumerate(values[1:], start=2)
            ]
        bulk_result = bulk_upsert_inventory(db, rows, source_label="google_sheets_pull")
        return {
            "ok": True,
            "skipped": False,
            "spreadsheet_id": spreadsheet_id,
            "source": "google_sheets_pull",
            **bulk_result,
        }
    except Exception as exc:
        logger.error("Google Sheets pull failed (%s)", type(exc).__name__)
        return {"ok": False, "skipped": False, "reason": _classify_google_error(exc)}
