"""Shared test helpers (imported as `from helpers import ...`)."""
import time

from pymongo import MongoClient
from pymongo.errors import OperationFailure

from conftest import TEST_URI

DAY = "2026-12-05"


def seed_charge(db, charge_id, amount=4500, refunded=0):
    db.charges.insert_one({"_id": charge_id, "customer_id": "cus_1", "amount_cents": amount,
                           "refunded_cents": refunded})


def user_client(db_name, user, password):
    """Connect as a database user created by setup_users (authSource = the test database)."""
    host = TEST_URI.split("@", 1)[1].split("/", 1)[0]
    rs = "&replicaSet=rs0" if "replicaSet=rs0" in TEST_URI else ""
    uri = f"mongodb://{user}:{password}@{host}/?authSource={db_name}{rs}"
    return MongoClient(uri, serverSelectionTimeoutMS=5000)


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
