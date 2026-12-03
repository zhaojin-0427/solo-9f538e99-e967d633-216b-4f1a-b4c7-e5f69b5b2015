from __future__ import annotations

import importlib
import sys

import pytest

sys.path.insert(0, ".")


@pytest.fixture()
def service():
    from app.db import Database
    from app.service import DutyService

    db = Database(":memory:")
    yield DutyService(db)
    db.close()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CLEARANCE_DB", str(tmp_path / "test.sqlite3"))
    monkeypatch.setenv("CLEARANCE_SEED_DEMO", "0")
    import app.main as main

    importlib.reload(main)
    from fastapi.testclient import TestClient

    with TestClient(main.app) as test_client:
        yield test_client


@pytest.fixture()
def seeded_service():
    from app.db import Database
    from app.seed import seed_if_empty
    from app.service import DutyService

    db = Database(":memory:")
    svc = DutyService(db)
    seed_if_empty(svc)
    yield svc
    db.close()
