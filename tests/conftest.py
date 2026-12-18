from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.database import Database
from src.inventory_engine import InventoryEngine
from src.web_app import create_app


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "test_stocksync.db"))
    database.init_db()
    database.seed_demo_data(force_reset=True)
    yield database


@pytest.fixture
def engine(db):
    yield InventoryEngine(db)


@pytest.fixture
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "api_test.db"), auto_seed=True)
    with TestClient(app) as test_client:
        yield test_client
