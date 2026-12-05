"""ensure_schema validators, indexes, policy seed, budget days, merchant_day."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
from pymongo.errors import DuplicateKeyError, WriteError

from app.db import ensure_budget_day, ensure_schema, get_client, merchant_day
from app.policy import DEFAULT_POLICY
from helpers import DAY, seed_charge

CAP = 100_000


def test_amount_validators_reject_bad_cents(db):
    ent = {"_id": "x:full", "charge_id": "x", "case_id": "c", "amount_cents": 4500, "day": DAY,
           "status": "authorized"}
    for bad in (45.5, 45.0, -1, "45", None):
        cases = [
            (db.entitlements, {**ent, "amount_cents": bad}),
            (db.budget_days, {"_id": "2030-01-01", "reserved_cents": bad, "cap_cents": CAP}),
            (db.budget_days, {"_id": "2030-01-02", "reserved_cents": 0, "cap_cents": bad}),
            (db.charges, {"_id": "ch_x", "customer_id": "c", "amount_cents": bad, "refunded_cents": 0}),
            (db.charges, {"_id": "ch_y", "customer_id": "c", "amount_cents": 4500, "refunded_cents": bad}),
        ]
        for coll, doc in cases:
            with pytest.raises(WriteError):
                coll.insert_one(doc)
    assert db.entitlements.count_documents({}) == 0


def test_validators_reject_float_updates_bad_status_and_missing_fields(db):
    seed_charge(db, "ch_1")
    with pytest.raises(WriteError):
        db.charges.update_one({"_id": "ch_1"}, {"$set": {"refunded_cents": 45.5}})
    with pytest.raises(WriteError):
        db.budget_days.update_one({"_id": DAY}, {"$inc": {"reserved_cents": 0.5}})
    ent = {"_id": "ch_1:full", "charge_id": "ch_1", "case_id": "c", "amount_cents": 4500,
           "day": DAY, "status": "authorized"}
    db.entitlements.insert_one(ent)
    for status in ("paid", "refunded", None):
        with pytest.raises(WriteError):
            db.entitlements.update_one({"_id": ent["_id"]}, {"$set": {"status": status}})
    with pytest.raises(WriteError):
        db.entitlements.insert_one({**ent, "_id": "z:full", "charge_id": "z", "status": "refunded"})
    with pytest.raises(WriteError):  # missing required fields
        db.entitlements.insert_one({"_id": "w:full", "charge_id": "w", "status": "authorized"})
    for ok in ("pending", "succeeded", "failed", "unknown"):
        db.entitlements.update_one({"_id": ent["_id"]}, {"$set": {"status": ok}})
    assert db.entitlements.find_one({"_id": ent["_id"]})["status"] == "unknown"


def test_extra_fields_are_allowed(db):
    db.charges.insert_one({"_id": "placeholder_stage1_charge", "customer_id": "c", "amount_cents": 4500,
                           "refunded_cents": 0, "order_id": "ORD-1001", "seed_key": "stage1_charge"})


def test_charge_id_is_unique_on_entitlements(db):
    base = {"case_id": "c", "amount_cents": 4500, "day": DAY, "status": "authorized"}
    db.entitlements.insert_one({**base, "_id": "ch_1:full", "charge_id": "ch_1"})
    with pytest.raises(DuplicateKeyError):
        db.entitlements.insert_one({**base, "_id": "card:intro_guarantee", "charge_id": "ch_1"})


def test_ensure_schema_is_idempotent_and_keeps_data(db):
    seed_charge(db, "ch_1")
    ensure_schema(db)
    ensure_schema(db)
    assert db.charges.count_documents({}) == 1
    with pytest.raises(WriteError):
        db.charges.insert_one({"_id": "ch_f", "customer_id": "c", "amount_cents": 45.5, "refunded_cents": 0})
    names = {i["name"] for i in db.entitlements.list_indexes()}
    assert "charge_id_unique" in names
    assert {"events_case_id", "events_entitlement_id"} <= {i["name"] for i in db.events.list_indexes()}


def test_policy_seeded_with_version_as_id_and_never_overwritten(db):
    v = DEFAULT_POLICY["version"]
    doc = db.policies.find_one({"_id": v})
    assert doc["version"] == v and doc["limits"] == DEFAULT_POLICY["limits"]
    assert db.policies.count_documents({}) == 1
    db.policies.update_one({"_id": v}, {"$set": {"limits.per_day_cents": 5}})
    ensure_schema(db)
    assert db.policies.find_one({"_id": v})["limits"]["per_day_cents"] == 5


def test_ensure_budget_day_defaults_to_policy_cap_and_is_race_safe(db):
    day = "2027-01-01"
    barrier = threading.Barrier(6)

    def go(_):
        barrier.wait()
        ensure_budget_day(db, day)

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(go, range(6)))
    assert db.budget_days.find_one({"_id": day}) == {
        "_id": day, "reserved_cents": 0, "cap_cents": DEFAULT_POLICY["limits"]["per_day_cents"]}
    ensure_budget_day(db, day, cap_cents=1)  # existing day is untouched
    assert db.budget_days.find_one({"_id": day})["cap_cents"] == DEFAULT_POLICY["limits"]["per_day_cents"]


def test_merchant_day_is_new_york_date():
    assert merchant_day(datetime(2026, 12, 6, 3, 30, tzinfo=timezone.utc)) == "2026-12-05"  # 22:30 EST
    assert merchant_day(datetime(2026, 12, 6, 5, 30, tzinfo=timezone.utc)) == "2026-12-06"
    assert merchant_day(datetime(2026, 7, 1, 3, 59, tzinfo=timezone.utc)) == "2026-06-30"  # EDT
    assert len(merchant_day()) == 10


def test_get_client_requires_env_without_root_fallback(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("MONGODB_URI_APP", raising=False)
    monkeypatch.delenv("MONGODB_URI_JUDGE", raising=False)
    monkeypatch.setenv("MONGODB_TEST_URI", "mongodb://root:pw@127.0.0.1/")
    for role in ("app", "judge"):
        with pytest.raises(RuntimeError):
            get_client(role)
    with pytest.raises(ValueError):
        get_client("root")
