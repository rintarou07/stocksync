# StockSync — Multi-Channel Inventory & Oversell Guard

StockSync keeps a small shop’s warehouse counts aligned across **Shopify**, **Etsy**, and **In-Store POS**. It records every stock movement inside atomic transactions, enforces per-channel safety buffers, expands storefront SKU aliases and multi-component bundles, supports bulk CSV/Excel stock imports and 2-way Google Sheets sync, and blocks concurrent orders before inventory can ever go negative.

> **Product Walkthrough Video (25s):** [showcase/stocksync-showcase.mp4](showcase/stocksync-showcase.mp4)

## Screenshots

| Inventory Matrix (Multi-Channel View) | Atomic Race-Condition & Buffer Guard |
| :---: | :---: |
| ![Inventory Matrix](showcase/01_inventory_matrix.png) | ![Race Condition & Buffer Guard](showcase/02_race_condition_buffer_guard.png) |
| **SKU Inspector, Bundles & Audit Timeline** | **Restock POs, Bulk CSV & 2-Way Sheets** |
| ![SKU Inspector Drawer](showcase/03_sku_inspector_drawer.png) | ![Restock & Exports](showcase/04_restock_and_exports.png) |

## How it works

```mermaid
flowchart LR
  O[Shopify, Etsy, POS orders] --> V[Webhook validation and SKU mapping]
  V --> T[Atomic SQLite inventory transaction]
  T -->|Enough stock| M[Stock movement ledger]
  T -->|Shortfall| B[Oversell block and alert]
  M --> P[Channel stock updates]
  M --> R[Restock suggestions and exports]
  P --> S[Google Sheets and Telegram]
```

The warehouse count is the source of truth. For each enabled channel, StockSync publishes `max(0, on_hand - safety_buffer)` and pauses online listings when the buffer is reached. Order deductions and bundle component checks run together under one SQLite write lock.

## Run with Python 3.11+

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python main.py --serve
```

Open <http://127.0.0.1:8001>. With no credentials in `.env`, the inventory portal, order simulators, and file exports work locally. Google Sheets and Telegram actions report that they are not configured.

Useful commands:

```bash
python main.py --seed
python main.py --reset-demo
python main.py --sync-sheets
```

## Run with Docker

```bash
docker compose up --build
```

The service listens on port `8001` and stores its database in `./data`.

## Webhook examples

Unsigned local Shopify demo request (leave `SHOPIFY_WEBHOOK_SECRET` blank):

```bash
curl -X POST http://127.0.0.1:8001/api/webhooks/shopify \
  -H 'Content-Type: application/json' \
  -d '{"id":9876543210,"name":"#1042","line_items":[{"sku":"SHP-MUG-BLK","quantity":1}]}'
```

When a Shopify webhook secret is configured, sign the exact body bytes and send the Base64 HMAC-SHA256 value:

```bash
BODY='{"id":9876543210,"name":"#1043","line_items":[{"sku":"SHP-GIFT-DUO","quantity":1}]}'
SIGNATURE=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SHOPIFY_WEBHOOK_SECRET" -binary | openssl base64 -A)
curl -X POST http://127.0.0.1:8001/api/webhooks/shopify \
  -H 'Content-Type: application/json' \
  -H "X-Shopify-Hmac-Sha256: $SIGNATURE" \
  -d "$BODY"
```

WooCommerce uses the same signing method with `WOOCOMMERCE_WEBHOOK_SECRET` and the `X-WC-Webhook-Signature` header. Its marketplace demo channel defaults to Etsy:

```bash
BODY='{"id":5541,"number":"WC-5541","line_items":[{"sku":"ETSY-OAK-COASTERS","quantity":1}]}'
SIGNATURE=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$WOOCOMMERCE_WEBHOOK_SECRET" -binary | openssl base64 -A)
curl -X POST 'http://127.0.0.1:8001/api/webhooks/woocommerce?channel_code=etsy' \
  -H 'Content-Type: application/json' \
  -H "X-WC-Webhook-Signature: $SIGNATURE" \
  -d "$BODY"
```

`POST /api/webhooks/pos` accepts `channel_code`, `external_order_id`, and `items` with `external_sku` and integer `quantity`. Repeated orders with the same channel and external ID are ignored safely.

## Main areas

- **Inventory Matrix:** warehouse counts, channel availability, and days of cover.
- **Live Sync Feed:** processed orders, blocked oversells, and webhook replays.
- **SKU & Bundle Map:** storefront aliases and multi-item bundle components.
- **Restock & Exports:** supplier suggestions, Excel workbooks, and a UTF-8 movement ledger.

Use **Import CSV / Excel** in the Inventory Matrix to add SKUs or update shelf counts from a `.csv` or `.xlsx` file; the template download shows the accepted columns. In **Restock & Exports**, **Sync Sheets** publishes the inventory and movement tabs, while **Pull from Google Sheets** applies edited `Inventory_Master` counts through the same audited bulk update flow. Google Sheets pull requires a Spreadsheet ID and service account file in Settings/environment; imports work locally without integration credentials.
