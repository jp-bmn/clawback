"""Shared test fixtures. Owner: Joel (agents read, don't edit).

fake_stripe   - stands in for stripe.Refund.create, honoring idempotency keys
test_db       - fresh MongoDB database per test on MONGO_TEST_URI (skips if unset)
mongo_client  - the client behind test_db, for transactions
today_budget  - helper that inserts today's budget_days document
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

MERCHANT_TZ = ZoneInfo(os.getenv("MERCHANT_TZ", "America/New_York"))
RESULTS = {"succeeded", "pending", "failed", "requires_action", "canceled", "connection_error"}


def _connection_error_cls():
    try:
        from stripe import APIConnectionError
    except ImportError:
        try:
            from stripe.error import APIConnectionError
        except ImportError:  # stripe not installed: tests still run against the fake
            class APIConnectionError(Exception):
                pass
    return APIConnectionError


class FakeStripe:
    """Behaves like Stripe for refunds: the same idempotency key always returns the
    refund it created first, and a connection error happens *after* Stripe created
    the refund (the "reply lost" case), so a retry with the same key recovers it."""

    def __init__(self):
        self.calls: list[dict] = []
        self.refunds: dict[str, SimpleNamespace] = {}  # idempotency_key -> refund
        self._script: list[str] = []
        self.APIConnectionError = _connection_error_cls()

    def script(self, *results: str) -> None:
        for r in results:
            if r not in RESULTS:
                raise ValueError(f"unknown fake result {r!r}; use one of {sorted(RESULTS)}")
        self._script.extend(results)

    def create(self, charge=None, amount=None, idempotency_key=None, **kwargs):
        self.calls.append({"charge": charge, "amount": amount, "idempotency_key": idempotency_key})
        if not isinstance(amount, int):
            raise TypeError("amount must be integer cents")
        result = self._script.pop(0) if self._script else "succeeded"
        existing = self.refunds.get(idempotency_key) if idempotency_key else None
        if existing is None:
            status = "succeeded" if result == "connection_error" else result
            existing = SimpleNamespace(id=f"re_test_{uuid.uuid4().hex[:12]}", status=status,
                                       charge=charge, amount=amount)
            if idempotency_key:
                self.refunds[idempotency_key] = existing
            else:
                self.refunds[existing.id] = existing
        if result == "connection_error":
            raise self.APIConnectionError("simulated lost reply")
        return existing


@pytest.fixture
def fake_stripe(monkeypatch):
    fake = FakeStripe()
    try:
        import stripe

        monkeypatch.setattr(stripe.Refund, "create", fake.create, raising=False)
    except ImportError:
        pass
    return fake


@pytest.fixture
def mongo_client():
    uri = os.getenv("MONGO_TEST_URI")
    if not uri:
        pytest.skip("MONGO_TEST_URI not set (run scripts/local_mongo.sh)")
    import pymongo

    client = pymongo.MongoClient(uri, serverSelectionTimeoutMS=3000)
    try:
        client.admin.command("ping")
    except Exception as e:
        pytest.skip(f"test MongoDB unreachable: {e.__class__.__name__}")
    yield client
    client.close()


@pytest.fixture
def test_db(mongo_client):
    name = f"clawback_test_{uuid.uuid4().hex[:8]}"
    db = mongo_client[name]
    yield db
    mongo_client.drop_database(name)


def merchant_day(now: datetime | None = None) -> str:
    return (now or datetime.now(MERCHANT_TZ)).astimezone(MERCHANT_TZ).date().isoformat()


def today_budget(db, reserved_cents: int = 0, cap_cents: int = 100_000) -> str:
    day = merchant_day()
    db.budget_days.replace_one(
        {"_id": day}, {"_id": day, "reserved_cents": reserved_cents, "cap_cents": cap_cents},
        upsert=True,
    )
    return day


# --- fixtures for the db, ledger, execute, reconcile, pipeline and API tests ---
from pymongo import MongoClient  # noqa: E402

from app.db import ensure_budget_day, ensure_schema  # noqa: E402

TEST_URI = os.environ.get(
    "MONGODB_TEST_URI", "mongodb://dev:devpass@127.0.0.1:27017/?authSource=admin&replicaSet=rs0"
)


@pytest.fixture(scope="session")
def mongo_admin():
    client = MongoClient(TEST_URI, serverSelectionTimeoutMS=2000)
    try:
        client.admin.command("ping")
    except Exception as e:
        pytest.skip(f"test MongoDB unreachable ({type(e).__name__}); start it with ~/mongo/start.sh")
    yield client
    client.close()


@pytest.fixture
def db(mongo_admin):
    """Fresh database with schema, validators and budget day 2026-12-05 (cap $1,000)."""
    database = mongo_admin[f"cb_test_{uuid.uuid4().hex[:12]}"]
    ensure_schema(database)
    ensure_budget_day(database, "2026-12-05")
    yield database
    for cmd in ("dropAllUsersFromDatabase", "dropAllRolesFromDatabase"):
        database.command(cmd)
    mongo_admin.drop_database(database.name)
