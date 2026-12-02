"""Integration tests for the overspend-risk API.

The app is pointed at a throwaway SQLite file so the suite runs without
Postgres or Redis.  Every test goes through the real FastAPI routes, the real
ORM models and the real business engine.
"""
import os
import tempfile

_db_dir = tempfile.mkdtemp(prefix="risk-db-")
os.environ["DATABASE_URL"] = f"sqlite:///{_db_dir}/test.db"
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6379/0")
os.environ.setdefault("JWT_SECRET", "test-secret-value-not-for-production")
os.environ.setdefault("JWT_ISSUER", "yangfan-25-binding-reserve")
os.environ.setdefault("ARTIFACTS_DIR", tempfile.mkdtemp(prefix="artifacts-"))
os.environ["SEED_DEMO"] = "false"

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="session")
def client():
    from src.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def accounts():
    from src.config.settings import Session
    from src.models.account import Account
    from src.utils.passwords import hash_password

    with Session.begin() as db:
        for role in ("analyst", "reviewer", "viewer"):
            email = f"{role}@demo.local"
            if db.get(Account, email) is None:
                db.add(Account(email=email, role=role, password_hash=hash_password("Yangfan-demo-2026")))


def login(client, email):
    response = client.post("/api/auth/login", json={"email": email, "password": "Yangfan-demo-2026"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}
