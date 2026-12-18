"""CSV and Excel inventory import with atomic stock-count updates."""

from __future__ import annotations

import csv
import io
import logging
import math
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from openpyxl import load_workbook

from src.database import Database
from src.inventory_engine import InventoryEngine
from src.outbound_sync import push_stock_updates

logger = logging.getLogger(__name__)

_ALIASES = {
    "sku_code": {"sku_code", "sku"},
    "name": {"name", "product_name"},
    "category": {"category"},
    "supplier_code": {"supplier_code"},
    "on_hand": {"on_hand", "quantity", "stock", "qty"},
    "reorder_point": {"reorder_point"},
    "avg_daily_sales": {"avg_daily_sales"},
    "unit_cost": {"unit_cost"},
    "retail_price": {"retail_price"},
}
_HEADER_TO_FIELD = {
    alias: field for field, aliases in _ALIASES.items() for alias in aliases
}
_REQUIRED_COLUMNS = {"sku_code", "on_hand"}
_MONEY_CENT = Decimal("0.01")


def _normalize_header(value: Any) -> str:
    return str(value or "").strip().lower().replace(" ", "_").replace("-", "_")


def _field_headers(headers: list[Any]) -> tuple[dict[str, int], set[str]]:
    positions: dict[str, int] = {}
    for index, header in enumerate(headers):
        field = _HEADER_TO_FIELD.get(_normalize_header(header))
        if field is not None and field not in positions:
            positions[field] = index
    return positions, set(positions)


def _rows_from_matrix(matrix: list[tuple[Any, ...]] | list[list[Any]]) -> list[dict[str, Any]]:
    headers = list(matrix[0]) if matrix else []
    positions, found = _field_headers(headers)
    if not _REQUIRED_COLUMNS.issubset(found):
        raise ValueError("Missing required columns: sku_code, on_hand")

    rows: list[dict[str, Any]] = []
    for row_number, values in enumerate(matrix[1:], start=2):
        cells = list(values)
        row: dict[str, Any] = {
            field: cells[index] if index < len(cells) else None
            for field, index in positions.items()
        }
        row["_row_number"] = row_number
        row["_has_data"] = any(value is not None and str(value).strip() for value in cells)
        rows.append(row)
    return rows


def parse_csv_rows(raw_bytes: bytes) -> list[dict[str, Any]]:
    """Decode a UTF-8 CSV and return rows with canonical field names."""
    try:
        content = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("CSV must use UTF-8 encoding") from exc
    try:
        matrix = list(csv.reader(io.StringIO(content, newline="")))
    except csv.Error as exc:
        raise ValueError("Invalid CSV file") from exc
    return _rows_from_matrix(matrix)


def parse_xlsx_rows(raw_bytes: bytes) -> list[dict[str, Any]]:
    """Read the Inventory_Master sheet, falling back to the active sheet."""
    try:
        workbook = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError("Invalid Excel file") from exc
    try:
        sheet = workbook["Inventory_Master"] if "Inventory_Master" in workbook.sheetnames else workbook.active
        matrix = list(sheet.iter_rows(values_only=True))
        return _rows_from_matrix(matrix)
    finally:
        workbook.close()


def _canonicalize_row(source: dict[str, Any], index: int) -> dict[str, Any]:
    result: dict[str, Any] = {
        "_row_number": source.get("_row_number", source.get("row_number", index + 2)),
        "_has_data": source.get("_has_data"),
    }
    for key, value in source.items():
        if key.startswith("_") or key == "row_number":
            continue
        field = _HEADER_TO_FIELD.get(_normalize_header(key))
        if field is not None and field not in result:
            result[field] = value
    return result


def _present(value: Any) -> bool:
    return value is not None and bool(str(value).strip())


def _parse_nonnegative_integer(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, (float, Decimal)):
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            return None
        if not number.is_finite() or number != number.to_integral_value():
            return None
        parsed = int(number)
    else:
        text = str(value).strip().replace(",", "")
        if not text:
            return None
        try:
            number = Decimal(text)
        except InvalidOperation:
            return None
        if not number.is_finite() or number != number.to_integral_value():
            return None
        parsed = int(number)
    return parsed if parsed >= 0 else None


def _parse_optional_integer(value: Any) -> int | None:
    return _parse_nonnegative_integer(value)


def _parse_optional_average(value: Any) -> float | None:
    if not _present(value):
        return None
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _parse_optional_money(value: Any) -> str | None:
    if not _present(value):
        return None
    try:
        cleaned = str(value).strip().lstrip("$€£").replace(",", "").strip()
        parsed = Decimal(cleaned)
        if not parsed.is_finite() or parsed < 0:
            return None
        return str(parsed.quantize(_MONEY_CENT, rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return None


def bulk_upsert_inventory(
    db: Database, rows: list[dict[str, Any]], source_label: str
) -> dict[str, Any]:
    """Validate rows, atomically apply stock counts, then publish changed SKUs."""
    errors: list[dict[str, Any]] = []
    valid_rows: list[dict[str, Any]] = []
    for index, source in enumerate(rows):
        row = _canonicalize_row(source, index)
        has_data = row.get("_has_data")
        if has_data is False or (has_data is None and not any(_present(v) for k, v in row.items() if not k.startswith("_"))):
            continue

        sku_value = row.get("sku_code")
        sku_code = str(sku_value).strip() if _present(sku_value) else ""
        row_number = row["_row_number"]
        try:
            row_number = int(row_number)
        except (TypeError, ValueError):
            row_number = index + 2
        if not sku_code:
            errors.append({"row": row_number, "sku_code": "", "error": "sku_code must not be empty"})
            continue

        on_hand = _parse_nonnegative_integer(row.get("on_hand"))
        if on_hand is None:
            errors.append(
                {"row": row_number, "sku_code": sku_code, "error": "on_hand must be an integer >= 0"}
            )
            continue
        row["sku_code"] = sku_code
        row["on_hand"] = on_hand
        valid_rows.append(row)

    created = 0
    updated = 0
    unchanged = 0
    changed_skus: set[str] = set()
    balances_before: dict[str, int] = {}
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        supplier_codes = {
            row[0] for row in conn.execute("SELECT supplier_code FROM suppliers").fetchall()
        }
        for row in valid_rows:
            sku_code = row["sku_code"]
            existing = conn.execute(
                "SELECT * FROM warehouse_skus WHERE sku_code = ?", (sku_code,)
            ).fetchone()
            new_on_hand = row["on_hand"]
            if existing is None:
                balances_before.setdefault(sku_code, 0)
                supplier_code = str(row.get("supplier_code", "")).strip() or None
                if supplier_code not in supplier_codes:
                    supplier_code = None
                reorder_point = _parse_optional_integer(row.get("reorder_point"))
                avg_daily_sales = _parse_optional_average(row.get("avg_daily_sales"))
                unit_cost = _parse_optional_money(row.get("unit_cost"))
                retail_price = _parse_optional_money(row.get("retail_price"))
                conn.execute(
                    """INSERT INTO warehouse_skus
                       (sku_code, name, category, supplier_code, on_hand, reorder_point,
                        avg_daily_sales, unit_cost, retail_price, active, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                    (
                        sku_code,
                        str(row.get("name")).strip() if _present(row.get("name")) else sku_code,
                        str(row.get("category")).strip() if _present(row.get("category")) else "General",
                        supplier_code,
                        new_on_hand,
                        5 if reorder_point is None else reorder_point,
                        0.0 if avg_daily_sales is None else avg_daily_sales,
                        unit_cost or "0.00",
                        retail_price or "0.00",
                        now_iso,
                        now_iso,
                    ),
                )
                conn.execute(
                    """INSERT INTO stock_movements
                       (sku_code, delta, balance_after, reason, channel_code, sync_event_id, note, created_at)
                       VALUES (?, ?, ?, 'MANUAL_AUDIT', NULL, NULL, ?, ?)""",
                    (sku_code, new_on_hand, new_on_hand, f"Bulk import ({source_label})", now_iso),
                )
                created += 1
                changed_skus.add(sku_code)
                continue

            old_on_hand = int(existing["on_hand"])
            balances_before.setdefault(sku_code, old_on_hand)
            delta = new_on_hand - old_on_hand
            metadata: dict[str, Any] = {}
            for field in ("name", "category"):
                value = row.get(field)
                if _present(value):
                    normalized = str(value).strip()
                    if normalized != existing[field]:
                        metadata[field] = normalized
            supplier_value = row.get("supplier_code")
            if _present(supplier_value):
                normalized_supplier = str(supplier_value).strip()
                if normalized_supplier in supplier_codes and normalized_supplier != existing["supplier_code"]:
                    metadata["supplier_code"] = normalized_supplier
            reorder_point = _parse_optional_integer(row.get("reorder_point")) if _present(row.get("reorder_point")) else None
            if reorder_point is not None and reorder_point != int(existing["reorder_point"]):
                metadata["reorder_point"] = reorder_point
            avg_daily_sales = _parse_optional_average(row.get("avg_daily_sales"))
            if avg_daily_sales is not None and avg_daily_sales != float(existing["avg_daily_sales"]):
                metadata["avg_daily_sales"] = avg_daily_sales
            unit_cost = _parse_optional_money(row.get("unit_cost"))
            if unit_cost is not None and unit_cost != str(existing["unit_cost"]):
                metadata["unit_cost"] = unit_cost
            retail_price = _parse_optional_money(row.get("retail_price"))
            if retail_price is not None and retail_price != str(existing["retail_price"]):
                metadata["retail_price"] = retail_price

            assignments = ["on_hand = ?", "updated_at = ?"]
            params: list[Any] = [new_on_hand, now_iso]
            for field, value in metadata.items():
                assignments.append(f"{field} = ?")
                params.append(value)
            params.append(sku_code)
            conn.execute(
                f"UPDATE warehouse_skus SET {', '.join(assignments)} WHERE sku_code = ?",
                params,
            )

            if delta != 0:
                conn.execute(
                    """INSERT INTO stock_movements
                       (sku_code, delta, balance_after, reason, channel_code, sync_event_id, note, created_at)
                       VALUES (?, ?, ?, 'MANUAL_AUDIT', NULL, NULL, ?, ?)""",
                    (sku_code, delta, new_on_hand, f"Stock count sync ({source_label})", now_iso),
                )
                updated += 1
                changed_skus.add(sku_code)
            elif metadata:
                updated += 1
            else:
                unchanged += 1
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    sorted_changed = sorted(changed_skus)
    outbound_pushes = push_stock_updates(db, sorted_changed) if sorted_changed else []
    if sorted_changed:
        InventoryEngine(db)._check_post_change_alerts(set(sorted_changed), balances_before, None)
    return {
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "skipped_errors": len(errors),
        "changed_skus": sorted_changed,
        "outbound_pushes_count": len(outbound_pushes),
        "errors": errors,
    }


def export_import_template_csv() -> bytes:
    """Return the UTF-8 BOM inventory import template with two sample rows."""
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(
        ["SKU_Code", "Product_Name", "Category", "On_Hand", "Reorder_Point", "Avg_Daily_Sales", "Unit_Cost", "Retail_Price"]
    )
    writer.writerow(["WH-MUG-BLK", "Matte Black Ceramic Mug", "Drinkware", 15, 5, 0.8, "4.25", "18.00"])
    writer.writerow(["WH-BOWL-CLAY", "Clay Serving Bowl", "Serveware", 12, 5, 0.2, "7.50", "32.00"])
    return output.getvalue().encode("utf-8-sig")
