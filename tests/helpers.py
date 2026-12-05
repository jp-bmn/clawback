"""Shared test helpers (imported as `from helpers import ...`)."""
import itertools
import threading
import time

from pymongo import MongoClient
from pymongo.errors import OperationFailure

from app.execute import APIConnectionError
from conftest import TEST_URI

DAY = "2026-12-05"


def seed_charge(db, charge_id, amount=4500, refunded=0):
    db.charges.insert_one({"_id": charge_id, "customer_id": "cus_1", "amount_cents": amount,
                           "refunded_cents": refunded, "disputed": False})


def user_client(db_name, user, password):
    """Connect as a database user created by setup_users (authSource = the test database)."""
    host = TEST_URI.split("@", 1)[1].split("/", 1)[0]
    rs = "&replicaSet=rs0" if "replicaSet=rs0" in TEST_URI else ""
    uri = f"mongodb://{user}:{password}@{host}/?authSource={db_name}{rs}"
    return MongoClient(uri, serverSelectionTimeoutMS=5000)


def setup_roles_db(admin_client, db_name, app_pw="app-pw-test", judge_pw="judge-pw-test"):
    from app.db import setup_users

    setup_users(admin_client, db_name, app_pw, judge_pw)


def eventually(fn, timeout=10):
    """Role grants can lag a moment (Atlas: ~30 s)."""
    deadline = time.time() + timeout
    while True:
        try:
            return fn()
        except OperationFailure:
            if time.time() > deadline:
                raise
            time.sleep(0.3)


def claim(db, n, charge_id=None, amount=4500, ent_id=None, day=DAY):
    from app.ledger import reserve

    charge_id = charge_id or f"ch_{n}"
    return reserve(db.client, db, f"case_{n}", ent_id or f"{charge_id}:full", charge_id, amount, day)


def budget(db, day=DAY):
    return db.budget_days.find_one({"_id": day})["reserved_cents"]


def types(db, ent_id):
    return sorted(e["type"] for e in db.events.find({"entitlement_id": ent_id}))


def reserved_ent(db, n=1, amount=4500):
    """Seed a charge and reserve it; returns the new `authorized` entitlement."""
    seed_charge(db, f"ch_{n}", amount)
    assert claim(db, n, amount=amount) == "reserved"
    return db.entitlements.find_one({"_id": f"ch_{n}:full"})


class FakeStripe:
    """Stands in for the stripe module: Refund.create/retrieve with call counters.

    Create is idempotent on idempotency_key like Stripe. `lose_replies=n` makes the next n
    create calls register the refund and then raise APIConnectionError (reply lost).
    """

    def __init__(self, status="succeeded", lose_replies=0):
        self.status = status
        self.lose_replies = lose_replies
        self.by_key = {}
        self.create_calls = []
        self.retrieve_calls = []
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self.Refund = self

    def create(self, charge, amount, idempotency_key):
        with self._lock:
            self.create_calls.append({"charge": charge, "amount": amount, "key": idempotency_key})
            if idempotency_key not in self.by_key:
                self.by_key[idempotency_key] = {"id": f"re_{next(self._ids)}", "status": self.status}
            refund = dict(self.by_key[idempotency_key])
            if self.lose_replies > 0:
                self.lose_replies -= 1
                raise APIConnectionError("connection reset before reply")
            return refund

    def retrieve(self, refund_id):
        with self._lock:
            self.retrieve_calls.append(refund_id)
            return next(dict(r) for r in self.by_key.values() if r["id"] == refund_id)
