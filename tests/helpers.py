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
