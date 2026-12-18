"""StockSync command line entrypoint."""

from __future__ import annotations

import argparse
import json
import logging

import uvicorn

from src.config import get_settings
from src.database import Database
from src.google_sheets import sync_google_sheets


def main() -> None:
    parser = argparse.ArgumentParser(description="StockSync local inventory hub")
    parser.add_argument("--serve", action="store_true", help="Run the local web server")
    parser.add_argument("--seed", action="store_true", help="Seed the demo catalog")
    parser.add_argument("--reset-demo", action="store_true", help="Reset the demo catalog")
    parser.add_argument("--sync-sheets", action="store_true", help="Sync Google Sheets once")
    args = parser.parse_args()
    settings = get_settings()
    db = Database(settings.db_path)

    if args.seed:
        db.seed_demo_data(force_reset=False)
        return
    if args.reset_demo:
        db.seed_demo_data(force_reset=True)
        return
    if args.sync_sheets:
        db.init_db()
        if settings.auto_seed and not db.list_skus():
            db.seed_demo_data(force_reset=False)
        print(json.dumps(sync_google_sheets(db), ensure_ascii=False))
        return

    logging.basicConfig(level=logging.INFO)
    uvicorn.run(
        "src.web_app:app",
        host=settings.host,
        port=settings.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
