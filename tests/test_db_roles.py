"""Database roles: clawback_app cannot touch events history; clawback_judge is read-only.

Needs a MongoDB with auth (the local replica set has it). Skipped if unreachable.
"""
import pytest
from pymongo.errors import OperationFailure

from app.db import setup_users
from helpers import eventually, user_client

APP_PW, JUDGE_PW = "app-pw-test", "judge-pw-test"


@pytest.fixture
def roles_db(db, mongo_admin):
    try:
        setup_users(mongo_admin, db.name, APP_PW, JUDGE_PW)
    except OperationFailure as e:
        pytest.skip(f"cannot create users/roles here: {e}")
    return db


def test_setup_users_is_idempotent(roles_db, mongo_admin):
    setup_users(mongo_admin, roles_db.name, "other-pw", JUDGE_PW)
    setup_users(mongo_admin, roles_db.name, APP_PW, JUDGE_PW)


def test_app_user_cannot_rewrite_events(roles_db):
    app = user_client(roles_db.name, "clawback_app", APP_PW)
    d = app[roles_db.name]
    inserted = eventually(lambda: d.events.insert_one({"case_id": "c1", "type": "x", "payload": {}}))
    assert d.events.find_one({"_id": inserted.inserted_id})["case_id"] == "c1"
    with pytest.raises(OperationFailure):
        d.events.update_one({"_id": inserted.inserted_id}, {"$set": {"type": "tampered"}})
    with pytest.raises(OperationFailure):
        d.events.delete_one({"_id": inserted.inserted_id})
    with pytest.raises(OperationFailure):
        d.events.delete_many({})
    assert d.events.find_one({"_id": inserted.inserted_id})["type"] == "x"
    app.close()


def test_app_user_can_use_the_money_collections_and_open_change_stream(roles_db):
    app = user_client(roles_db.name, "clawback_app", APP_PW)
    d = app[roles_db.name]
    d.charges.insert_one({"_id": "ch_1", "customer_id": "c", "amount_cents": 4500, "refunded_cents": 0})
    eventually(lambda: d.entitlements.insert_one(
        {"_id": "ch_1:full", "charge_id": "ch_1", "case_id": "c", "amount_cents": 4500,
         "day": "2026-12-05", "status": "authorized"}))
    assert d.entitlements.update_one({"_id": "ch_1:full"}, {"$set": {"status": "unknown"}}).modified_count == 1
    assert d.budget_days.update_one({"_id": "2026-12-05"}, {"$inc": {"reserved_cents": 1}}).modified_count == 1
    assert d.cases.insert_one({"request_id": "r1"}).acknowledged
    # the reconciler needs to open a change stream on entitlements
    with d.entitlements.watch(max_await_time_ms=100) as stream:
        assert stream.try_next() is None
    assert d.entitlements.delete_one({"_id": "ch_1:full"}).deleted_count == 1
    app.close()


def test_judge_user_is_read_only(roles_db):
    roles_db.cases.insert_one({"request_id": "r1"})
    roles_db.events.insert_one({"case_id": "c1", "type": "x", "payload": {}})
    roles_db.customers.insert_one({"_id": "cus_1", "billing_contact": "secret@example.com"})
    judge = user_client(roles_db.name, "clawback_judge", JUDGE_PW)
    d = judge[roles_db.name]
    assert eventually(lambda: d.cases.count_documents({})) == 1
    assert d.events.count_documents({}) == 1
    assert d.budget_days.count_documents({}) == 1
    for coll in ("cases", "events", "budget_days", "entitlements", "charges", "customers", "policies"):
        with pytest.raises(OperationFailure):
            d[coll].insert_one({"x": 1})
    with pytest.raises(OperationFailure):
        d.cases.update_one({}, {"$set": {"x": 1}})
    with pytest.raises(OperationFailure):
        d.events.delete_one({})
    for coll in ("entitlements", "customers", "charges", "policies"):
        with pytest.raises(OperationFailure):
            d[coll].find_one()
    judge.close()
