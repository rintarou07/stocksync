from __future__ import annotations

import csv
import io
from types import SimpleNamespace

from openpyxl import Workbook


def _csv_upload(rows: list[list[object]]) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerows(rows)
    return output.getvalue().encode("utf-8")


def test_bulk_import_csv_creates_updates_and_logs_audit_movements(client):
    payload = _csv_upload(
        [
            ["SKU_Code", "On_Hand", "Unit_Cost"],
            ["WH-MUG-BLK", 15, ""],
            ["WH-COASTER-OAK", 18, ""],
            ["WH-BOWL-CLAY", 12, "7.50"],
        ]
    )
    response = client.post(
        "/api/inventory/import",
        files={"file": ("inventory.csv", payload, "text/csv")},
    )

    assert response.status_code == 200
    result = response.json()
    assert result["created"] == 1
    assert result["updated"] == 1
    assert result["unchanged"] == 1
    assert result["skipped_errors"] == 0
    assert result["source"] == "csv_upload"
    db = client.app.state.db
    assert db.get_sku("WH-MUG-BLK")["on_hand"] == 15
    assert db.get_sku("WH-BOWL-CLAY")["on_hand"] == 12
    mug_moves = [row for row in db.list_movements("WH-MUG-BLK") if row["reason"] == "MANUAL_AUDIT"]
    assert any(row["delta"] == 12 and row["note"] == "Stock count sync (csv_upload)" for row in mug_moves)
    bowl_moves = [row for row in db.list_movements("WH-BOWL-CLAY") if row["reason"] == "MANUAL_AUDIT"]
    assert any(row["delta"] == 12 and row["note"] == "Bulk import (csv_upload)" for row in bowl_moves)
    coaster_moves = [row for row in db.list_movements("WH-COASTER-OAK") if row["reason"] == "MANUAL_AUDIT"]
    assert coaster_moves == []


def test_bulk_import_xlsx_updates_stock_and_pushes_channels(client):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Inventory_Master"
    sheet.append(["SKU_Code", "Product_Name", "On_Hand"])
    sheet.append(["WH-POUR-KETTLE", "Pour Over Kettle", 10])
    sheet.append(["WH-CANDLE-CEDAR", "Cedar Candle", 8])
    output = io.BytesIO()
    workbook.save(output)

    response = client.post(
        "/api/inventory/import",
        files={"file": ("inventory.xlsx", output.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )

    assert response.status_code == 200
    result = response.json()
    assert result["updated"] == 2
    assert result["outbound_pushes_count"] >= 6
    inventory = client.get("/api/dashboard").json()["inventory"]
    kettle = next(row for row in inventory if row["sku_code"] == "WH-POUR-KETTLE")
    assert kettle["on_hand"] == 10
    assert all(kettle["channels"][channel]["status"] == "LIVE" for channel in ("shopify", "etsy", "pos"))


def test_bulk_import_rejects_negative_or_invalid_rows_cleanly(client):
    payload = _csv_upload(
        [
            ["SKU_Code", "On_Hand"],
            ["WH-MUG-BLK", 9],
            ["WH-COASTER-OAK", -5],
            ["WH-VASE-CLAY", "abc"],
        ]
    )
    response = client.post(
        "/api/inventory/import",
        files={"file": ("inventory.csv", payload, "text/csv")},
    )

    assert response.status_code == 200
    result = response.json()
    assert result["updated"] == 1
    assert result["skipped_errors"] == 2
    assert len(result["errors"]) == 2
    assert [row["row"] for row in result["errors"]] == [3, 4]
    assert all(row["error"] == "on_hand must be an integer >= 0" for row in result["errors"])
    assert client.app.state.db.get_sku("WH-MUG-BLK")["on_hand"] == 9


def test_bulk_import_unsupported_extension_returns_400(client):
    unsupported = client.post(
        "/api/inventory/import", files={"file": ("inventory.txt", b"SKU_Code,On_Hand\nA,1", "text/plain")}
    )
    missing_column = client.post(
        "/api/inventory/import",
        files={"file": ("inventory.csv", b"SKU_Code,Name\nA,Item", "text/csv")},
    )
    assert unsupported.status_code == 400
    assert missing_column.status_code == 400
    assert missing_column.json()["detail"] == "Missing required columns: sku_code, on_hand"


def test_import_template_csv_download_valid_headers(client):
    response = client.get("/api/export/import-template.csv")
    assert response.status_code == 200
    assert response.content.startswith(b"\xef\xbb\xbf")
    assert "text/csv" in response.headers["content-type"]
    assert 'filename="stocksync_import_template.csv"' in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert rows[0] == [
        "SKU_Code", "Product_Name", "Category", "On_Hand", "Reorder_Point",
        "Avg_Daily_Sales", "Unit_Cost", "Retail_Price",
    ]
    assert len(rows) >= 3
    assert rows[1][0] == "WH-MUG-BLK"
    assert rows[2][0] == "WH-BOWL-CLAY"


def test_google_sheets_pull_graceful_skip_and_mocked_two_way_sync(client, monkeypatch, tmp_path):
    import src.google_sheets as sheets

    credential_file = tmp_path / "service_account.json"
    monkeypatch.setattr(
        sheets,
        "get_settings",
        lambda: SimpleNamespace(google_service_account_path=str(credential_file)),
    )
    db = client.app.state.db
    db.update_app_settings({"google_spreadsheet_id": "test-spreadsheet"})
    skipped = client.post("/api/integrations/google-sheets/pull")
    assert skipped.status_code == 200
    assert skipped.json() == {"ok": False, "skipped": True, "reason": "not_configured"}

    credential_file.write_text("mock credentials", encoding="utf-8")

    class FakeCredentials:
        def refresh(self, request):
            return None

    headers = ["SKU_Code", "Product_Name", "On_Hand"]
    sheet_values = [headers, ["WH-MUG-BLK", "Matte Black Mug", "20"], ["WH-CARAFE-GLS", "Glass Carafe", "8"]]

    class FakeValues:
        def get(self, **kwargs):
            assert kwargs == {"spreadsheetId": "test-spreadsheet", "range": "Inventory_Master!A1:Z"}
            return self

        def execute(self):
            return {"values": sheet_values}

    class FakeSpreadsheets:
        def values(self):
            return FakeValues()

    class FakeService:
        def spreadsheets(self):
            return FakeSpreadsheets()

    monkeypatch.setattr(sheets.service_account.Credentials, "from_service_account_file", lambda *args, **kwargs: FakeCredentials())
    monkeypatch.setattr(sheets, "build", lambda *args, **kwargs: FakeService())

    response = client.post("/api/integrations/google-sheets/pull")
    assert response.status_code == 200
    result = response.json()
    assert result["ok"] is True
    assert result["created"] == 1
    assert result["updated"] == 1
    assert db.get_sku("WH-MUG-BLK")["on_hand"] == 20
    assert db.get_sku("WH-CARAFE-GLS")["on_hand"] == 8
    assert result["outbound_pushes_count"] >= 6


def test_bulk_import_parses_formatted_integers_and_currency_strings(client):
    payload = _csv_upload(
        [
            ["SKU", "Quantity", "Unit_Cost", "Retail_Price"],
            ["WH-MUG-BLK", "1,200", "$7.50", "$25.00"],
            ["WH-VASE-CLAY", "15.0", "$8.25", "$35.00"],
            ["WH-COASTER-OAK", "12.5", "$4.00", "$18.00"],
        ]
    )
    response = client.post(
        "/api/inventory/import",
        files={"file": ("formatted.csv", payload, "text/csv")},
    )
    assert response.status_code == 200
    result = response.json()
    assert result["updated"] == 2
    assert result["skipped_errors"] == 1
    assert result["errors"][0]["sku_code"] == "WH-COASTER-OAK"
    db = client.app.state.db
    assert db.get_sku("WH-MUG-BLK")["on_hand"] == 1200
    assert db.get_sku("WH-MUG-BLK")["unit_cost"] == "7.50"
    assert db.get_sku("WH-MUG-BLK")["retail_price"] == "25.00"
    assert db.get_sku("WH-VASE-CLAY")["on_hand"] == 15
    assert db.get_sku("WH-VASE-CLAY")["unit_cost"] == "8.25"
