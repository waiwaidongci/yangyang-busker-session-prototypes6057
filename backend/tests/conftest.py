import os
import sys
from pathlib import Path

import fakeredis
import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

PG_DSN = os.environ.get("TEST_DATABASE_URL", "postgresql://lab@127.0.0.1:15432/lab_inquiry_test")

os.environ.setdefault("DATABASE_URL", PG_DSN)
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("JWT_SECRET", "test-secret-" + "x" * 40)
os.environ["SEED_DEMO"] = "false"
os.environ["DEMO_PASSWORD"] = "Local-busker-2026!"

import src.cache as cache  # noqa: E402
from src.database import migrate, pool  # noqa: E402


@pytest.fixture(scope="session")
def database():
    pool.open(wait=True)
    migrate()
    yield
    pool.close()


@pytest.fixture()
def redis_client():
    fresh = fakeredis.FakeRedis()
    original = cache.client
    cache.client = fresh
    yield fresh
    cache.client = original


@pytest.fixture()
def clean(database, redis_client):
    from fastapi.testclient import TestClient

    from scripts.seed_demo import seed
    from src.app import app

    with pool.connection() as conn:
        conn.execute(
            "TRUNCATE inquiry_events, inquiry_stops, inquiry_cards, inquiry_sessions, "
            "reviews, runs, datasets, audit_events, users RESTART IDENTITY CASCADE"
        )
    seed()
    return TestClient(app)


def login(client, username):
    response = client.post("/api/auth/login", json={"username": username, "password": "Local-busker-2026!"})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def drain():
    from src.services import compute
    processed = 0
    while compute.process_one():
        processed += 1
    return processed


@pytest.fixture()
def auth(clean):
    class Tokens:
        analyst = login(clean, "analyst")
        reviewer = login(clean, "reviewer")
        reader = login(clean, "reader")

    return clean, Tokens()


def dataset_id(client, token, name="xingdi-public-performances-B31.csv"):
    response = client.get("/api/public-performance-session-categories", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    return next(item["id"] for item in response.json() if item["name"] == name)


def approved_run(client, tokens):
    token = tokens.analyst
    created = client.post(
        "/api/runs", json={"dataset_id": dataset_id(client, token)},
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "run-1"},
    )
    assert created.status_code == 202, created.text
    drain()
    run_id = created.json()["id"]
    reviewed = client.put(
        f"/api/runs/{run_id}/review", json={"verdict": "approve", "note": "Meets the 0.22 gate."},
        headers={"Authorization": f"Bearer {tokens.reviewer}"},
    )
    assert reviewed.status_code == 200, reviewed.text
    return run_id
