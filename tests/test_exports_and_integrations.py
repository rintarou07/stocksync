from __future__ import annotations

import csv
import io
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from openpyxl import load_workbook

from src.exporter import export_inventory_xlsx, export_ledger_csv, export_restock_po_xlsx
from src.google_sheets import sync_google_sheets
from src.telegram_bot import send_inventory_alert


def test_export_inventory_xlsx_two_tabs_and_headers(db):
    workbook = load_workbook(io.BytesIO(export_inventory_xlsx(db)))
    assert workbook.sheetnames == ["Inventory_Master", "Movement_Ledger"]
    inventory = workbook["Inventory_Master"]
    assert inventory.max_row == 7
    assert [cell.value for cell in inventory[1]] == [
        "SKU_Code", "Product_Name", "Category", "Supplier", "On_Hand", "Shopify_Qty",
        "Etsy_Qty", "POS_Qty", "Days_of_Cover", "Health_Status", "Unit_Cost", "Retail_Price",
    ]
    assert [cell.value for cell in workbook["Movement_Ledger"][1]] == [
        "Timestamp_UTC", "SKU_Code", "Delta", "Balance_After", "Reason", "Channel", "Note",
    ]


def test_export_restock_po_xlsx_decimal_totals(db):
    workbook = load_workbook(io.BytesIO(export_restock_po_xlsx(db)), data_only=True)
    sheet = workbook["Restock_PO"]
    headers = [cell.value for cell in sheet[1]]
    assert headers == [
        "Supplier", "Supplier_Email", "SKU_Code", "Product_Name", "On_Hand",
        "Days_of_Cover", "Order_Qty", "Unit_Cost", "Line_Total",
    ]
    rows = [
        [sheet.cell(index, col).value for col in range(1, 10)]
        for index in range(2, sheet.max_row)
    ]
    assert {row[2] for row in rows} == {
        sku["sku_code"] for sku in db.list_skus()
        if sku["on_hand"] <= sku["reorder_point"]
        or (sku["avg_daily_sales"] > 0 and round(sku["on_hand"] / sku["avg_daily_sales"], 1) <= 5)
    }
    line_totals = sum((Decimal(str(row[8])) for row in rows), Decimal("0.00"))
    assert Decimal(str(sheet.cell(sheet.max_row, 9).value)) == line_totals


def test_export_ledger_csv_utf8_bom(db):
    content = export_ledger_csv(db)
    assert content.startswith(b"\xef\xbb\xbf")
    text = content.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text)))
    movements = db.list_movements(limit=500)
    assert len(rows) == len(movements)
    assert {row["SKU_Code"] for row in rows} == {row["sku_code"] for row in movements}


def test_google_sheets_graceful_skip_and_mocked_sync(db, tmp_path, monkeypatch):
    skipped = sync_google_sheets(db)
    assert skipped == {"ok": False, "skipped": True, "reason": "not_configured"}

    credential_file = tmp_path / "service-account.json"
    credential_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        "src.google_sheets.get_settings",
        lambda: SimpleNamespace(google_service_account_path=str(credential_file)),
    )
    credentials = MagicMock()
    monkeypatch.setattr(
        "src.google_sheets.service_account.Credentials.from_service_account_file",
        lambda *args, **kwargs: credentials,
    )
    service = MagicMock()
    api = service.spreadsheets.return_value
    api.get.return_value.execute.return_value = {
        "sheets": [
            {"properties": {"title": "Inventory_Master"}},
            {"properties": {"title": "Movement_Ledger"}},
        ]
    }
    api.batchUpdate.return_value.execute.return_value = {}
    api.values.return_value.batchClear.return_value.execute.return_value = {}
    api.values.return_value.batchUpdate.return_value.execute.return_value = {}
    monkeypatch.setattr("src.google_sheets.build", lambda *args, **kwargs: service)
    db.update_app_settings({"google_spreadsheet_id": "sheet-123"})

    result = sync_google_sheets(db)
    assert result["ok"] is True and result["skipped"] is False
    assert result["inventory_rows"] == 6
    assert result["ledger_rows"] == len(db.list_movements(limit=500))
    body = api.values.return_value.batchUpdate.call_args.kwargs["body"]
    written_ranges = {entry["range"] for entry in body["data"]}
    assert written_ranges == {"Inventory_Master!A1", "Movement_Ledger!A1"}
    cleared = api.values.return_value.batchClear.call_args.kwargs["body"]["ranges"]
    assert "Inventory_Master!A:Z" in cleared and "Movement_Ledger!A:Z" in cleared


def test_telegram_alert_mock_and_cooldown_deduplication(db, monkeypatch):
    payload = {
        "sku": db.get_sku("WH-MUG-BLK"),
        "metrics": {
            "days_of_cover": 2.0,
            "suggested_reorder_qty": 18,
            "reorder_est_cost": "117.00",
            "channels": {},
        },
    }
    assert send_inventory_alert(db, "LOW_STOCK", payload)["skipped"] is True

    db.update_app_settings({"telegram_bot_token": "123456:token", "telegram_chat_id": "chat-1"})
    response = MagicMock()
    response.json.return_value = {"ok": True}
    monkeypatch.setattr("src.telegram_bot.httpx.post", MagicMock(return_value=response))
    post = __import__("src.telegram_bot", fromlist=["httpx"]).httpx.post
    first = send_inventory_alert(db, "LOW_STOCK", payload)
    second = send_inventory_alert(db, "LOW_STOCK", payload)
    assert first["ok"] is True and first["triggered"] is True
    assert second["skipped"] is True and second["reason"] == "cooldown"
    assert post.call_count == 1

    oversell_payload = {
        "sku": db.get_sku("WH-MUG-BLK"),
        "channel_code": "shopify",
        "external_order_id": "ORD-SHORT",
        "required": 4,
        "available": 3,
    }
    oversell = send_inventory_alert(db, "OVERSELL_BLOCKED", oversell_payload)
    assert oversell["ok"] is True and oversell["triggered"] is True
    assert post.call_count == 2
    message = post.call_args.kwargs["json"]["text"]
    assert "WH-MUG-BLK" in message and "Requested:</b> 4" in message and "Available:</b> 3" in message
    with db.connect() as conn:
        delivered = conn.execute(
            "SELECT COUNT(*) FROM alert_log WHERE alert_type = 'LOW_STOCK' AND delivered = 1"
        ).fetchone()[0]
    assert delivered == 1


def test_telegram_failed_delivery_does_not_block_retry_and_surfaces_safe_detail(db, monkeypatch):
    from src.telegram_bot import send_test_alert

    db.update_app_settings({"telegram_bot_token": "999999:secret_tok", "telegram_chat_id": "bad-chat"})
    payload = {
        "sku": db.get_sku("WH-MUG-BLK"),
        "metrics": {
            "days_of_cover": 1.0,
            "suggested_reorder_qty": 15,
            "reorder_est_cost": "97.50",
            "channels": {},
        },
    }
    fail_resp = MagicMock(status_code=400)
    fail_resp.json.return_value = {"ok": False, "description": "Bad Request: chat not found"}
    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {"ok": True}

    monkeypatch.setattr("src.telegram_bot.httpx.post", MagicMock(return_value=fail_resp))
    first = send_inventory_alert(db, "LOW_STOCK", payload)
    assert first["ok"] is False and first["triggered"] is False

    test_fail = send_test_alert(db)
    assert test_fail["ok"] is False and test_fail["skipped"] is False
    assert test_fail["detail"] == "Bad Request: chat not found"
    assert "secret_tok" not in str(test_fail)

    monkeypatch.setattr("src.telegram_bot.httpx.post", MagicMock(return_value=ok_resp))
    retry_after_failure = send_inventory_alert(db, "LOW_STOCK", payload)
    assert retry_after_failure["ok"] is True and retry_after_failure["triggered"] is True


def test_google_sheets_classifies_403_and_404_errors(db, tmp_path, monkeypatch):
    from googleapiclient.errors import HttpError

    credential_file = tmp_path / "service-account.json"
    credential_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        "src.google_sheets.get_settings",
        lambda: SimpleNamespace(google_service_account_path=str(credential_file)),
    )
    monkeypatch.setattr(
        "src.google_sheets.service_account.Credentials.from_service_account_file",
        lambda *args, **kwargs: MagicMock(),
    )
    db.update_app_settings({"google_spreadsheet_id": "sheet-403"})

    for status_code, expected_reason in [(403, "permission_denied"), (404, "spreadsheet_not_found")]:
        service = MagicMock()
        service.spreadsheets.return_value.get.return_value.execute.side_effect = HttpError(
            resp=SimpleNamespace(status=status_code, reason="Error"), content=b"{}"
        )
        monkeypatch.setattr("src.google_sheets.build", lambda *args, **kwargs: service)
        res = sync_google_sheets(db)
        assert res == {"ok": False, "skipped": False, "reason": expected_reason}


def test_env_settings_backfill_blank_db_values_without_overwriting_saved(tmp_path, monkeypatch):
    from src.database import Database

    db_file = tmp_path / "env_backfill.db"
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_SPREADSHEET_ID", raising=False)

    db1 = Database(db_file)
    db1.init_db()
    db1.update_app_settings({"google_spreadsheet_id": "ui-saved-sheet"})

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-bot-1234")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "env-chat-5678")
    monkeypatch.setenv("GOOGLE_SPREADSHEET_ID", "env-sheet-should-not-overwrite")

    db2 = Database(db_file)
    db2.init_db()
    settings = db2.get_app_settings()
    assert settings["telegram_bot_token"] == "env-bot-1234"
    assert settings["telegram_chat_id"] == "env-chat-5678"
    assert settings["google_spreadsheet_id"] == "ui-saved-sheet"
