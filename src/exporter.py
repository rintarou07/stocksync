"""Excel and CSV exports built entirely in memory."""

from __future__ import annotations

import csv
import io
from decimal import Decimal
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from src.database import Database
from src.inventory_engine import compute_po_line_cost, compute_sku_metrics

_HEADER_FILL = PatternFill("solid", fgColor="191816")
_HEADER_FONT = Font(color="FFFFFF", bold=True)
_TOTAL_FILL = PatternFill("solid", fgColor="E5E2DA")
_MONEY_FORMAT = '"$"#,##0.00'


def _fit_columns(sheet: Any) -> None:
    for column_cells in sheet.columns:
        values = [str(cell.value or "") for cell in column_cells]
        width = min(max(max((len(value) for value in values), default=10) + 2, 10), 46)
        sheet.column_dimensions[column_cells[0].column_letter].width = width


def _style_header(sheet: Any) -> None:
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(vertical="center")


def _metrics(db: Database) -> list[dict[str, Any]]:
    channels = db.list_channels()
    settings = db.get_app_settings()
    return [compute_sku_metrics(row, channels, settings) for row in db.list_skus()]


def export_inventory_xlsx(db: Database) -> bytes:
    workbook = Workbook()
    inventory = workbook.active
    inventory.title = "Inventory_Master"
    inventory_headers = [
        "SKU_Code",
        "Product_Name",
        "Category",
        "Supplier",
        "On_Hand",
        "Shopify_Qty",
        "Etsy_Qty",
        "POS_Qty",
        "Days_of_Cover",
        "Health_Status",
        "Unit_Cost",
        "Retail_Price",
    ]
    inventory.append(inventory_headers)
    for row in _metrics(db):
        supplier_name = row.get("supplier_name") or ""
        inventory.append(
            [
                row["sku_code"],
                row["name"],
                row["category"],
                supplier_name,
                row["on_hand"],
                row["channels"].get("shopify", {}).get("published_qty", 0),
                row["channels"].get("etsy", {}).get("published_qty", 0),
                row["channels"].get("pos", {}).get("published_qty", 0),
                row["days_of_cover"],
                row["health_status"],
                row["unit_cost"],
                row["retail_price"],
            ]
        )
    _style_header(inventory)
    _fit_columns(inventory)

    ledger = workbook.create_sheet("Movement_Ledger")
    ledger_headers = [
        "Timestamp_UTC",
        "SKU_Code",
        "Delta",
        "Balance_After",
        "Reason",
        "Channel",
        "Note",
    ]
    ledger.append(ledger_headers)
    with db.connect() as conn:
        movements = conn.execute(
            "SELECT created_at, sku_code, delta, balance_after, reason, channel_code, note "
            "FROM stock_movements ORDER BY created_at, id"
        ).fetchall()
    for movement in movements:
        ledger.append(list(movement))
    _style_header(ledger)
    _fit_columns(ledger)

    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def export_restock_po_xlsx(db: Database) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Restock_PO"
    headers = [
        "Supplier",
        "Supplier_Email",
        "SKU_Code",
        "Product_Name",
        "On_Hand",
        "Days_of_Cover",
        "Order_Qty",
        "Unit_Cost",
        "Line_Total",
    ]
    sheet.append(headers)
    metrics = [row for row in _metrics(db) if row["suggested_reorder_qty"] > 0]
    metrics.sort(key=lambda row: (row.get("supplier_name") or "", row["sku_code"]))
    grand_total = Decimal("0.00")
    for row in metrics:
        sku = db.get_sku(row["sku_code"]) or {}
        line_total = compute_po_line_cost(row["suggested_reorder_qty"], str(sku.get("unit_cost", "0.00")))
        grand_total += line_total
        sheet.append(
            [
                row.get("supplier_name") or "",
                "",
                row["sku_code"],
                row["name"],
                row["on_hand"],
                row["days_of_cover"],
                row["suggested_reorder_qty"],
                Decimal(str(row["unit_cost"])),
                line_total,
            ]
        )
    suppliers = {row["supplier_code"]: row for row in db.list_suppliers()}
    for index, row in enumerate(metrics, start=2):
        sku = db.get_sku(row["sku_code"]) or {}
        supplier = suppliers.get(sku.get("supplier_code"), {})
        sheet.cell(index, 2, supplier.get("email", ""))
    total_row = sheet.max_row + 1
    sheet.cell(total_row, 8, "Grand Total")
    sheet.cell(total_row, 9, grand_total)
    for cell in sheet[total_row]:
        cell.fill = _TOTAL_FILL
        cell.font = Font(bold=True)
    _style_header(sheet)
    for row in sheet.iter_rows(min_row=2, min_col=8, max_col=9):
        row[0].number_format = _MONEY_FORMAT
        row[1].number_format = _MONEY_FORMAT
    _fit_columns(sheet)

    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def export_ledger_csv(db: Database) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(
        ["Timestamp_UTC", "SKU_Code", "Delta", "Balance_After", "Reason", "Channel", "Note"]
    )
    with db.connect() as conn:
        movements = conn.execute(
            "SELECT created_at, sku_code, delta, balance_after, reason, channel_code, note "
            "FROM stock_movements ORDER BY created_at, id"
        ).fetchall()
    writer.writerows(movements)
    return output.getvalue().encode("utf-8-sig")
