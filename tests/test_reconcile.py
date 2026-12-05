"""reconcile(): change-stream retry of `unknown` entitlements with the same idempotency key."""
import threading
import time

from app.execute import execute
from app.reconcile import attempt, reconcile, stranded
from helpers import FakeStripe, budget, eventually, reserved_ent, setup_roles_db, types, user_client


def test_attempt_logs_event_and_retries_with_same_key(db):
    ent = reserved_ent(db)
    stripe = FakeStripe(lose_replies=1)
    out = execute(db, ent, stripe)
    assert out["status"] == "unknown"
    out = attempt(db, out, stripe)
    assert out["status"] == "succeeded"
    assert out["stripe_refund_id"] == stripe.by_key[ent["_id"]]["id"]
    assert [c["key"] for c in stripe.create_calls] == [ent["_id"], ent["_id"]]
    assert len(stripe.by_key) == 1
    assert budget(db) == 4500
    assert types(db, ent["_id"]) == ["reconcile_attempt", "reserved", "stripe_result", "stripe_unreachable"]


def test_attempt_skips_entitlements_that_are_no_longer_active(db):
    ent = reserved_ent(db)
    stripe = FakeStripe()
    assert execute(db, ent, stripe)["status"] == "succeeded"
    assert attempt(db, ent, stripe)["status"] == "succeeded"  # stale doc
    assert len(stripe.create_calls) == 1
    assert db.events.count_documents({"type": "reconcile_attempt"}) == 0


def test_reconcile_change_stream_recovers_lost_reply(db):
    stripe = FakeStripe(lose_replies=1)
    stop, ready = threading.Event(), threading.Event()
    worker = threading.Thread(target=reconcile, kwargs={"db": db, "stripe_client": stripe,
                                                       "stop": stop, "ready": ready})
    worker.start()
    try:
        assert ready.wait(10)
        ent = reserved_ent(db)  # after startup, so only the change stream can pick it up
        assert execute(db, ent, stripe)["status"] == "unknown"
        for _ in range(100):
            cur = db.entitlements.find_one({"_id": ent["_id"]})
            if cur["status"] == "succeeded":
                break
            threading.Event().wait(0.1)
    finally:
        stop.set()
        worker.join(10)
    assert cur["status"] == "succeeded"
    assert cur["stripe_refund_id"] == stripe.by_key[ent["_id"]]["id"]
    assert len(stripe.by_key) == 1
    assert [c["key"] for c in stripe.create_calls] == [ent["_id"]] * 2
    assert "reconcile_attempt" in types(db, ent["_id"])


def test_reconcile_startup_sweep_and_no_loop_when_still_unknown(db):
    ent = reserved_ent(db)
    stripe = FakeStripe(lose_replies=99)  # Stripe stays unreachable
    assert execute(db, ent, stripe)["status"] == "unknown"
    stop, ready = threading.Event(), threading.Event()
    result = []
    worker = threading.Thread(target=lambda: result.append(
        reconcile(db, stripe, stop, ready)))
    worker.start()
    assert ready.wait(10)
    threading.Event().wait(1.5)  # a loop would keep calling Stripe
    stop.set()
    worker.join(10)
    assert result == [1]  # the startup sweep only
    assert len(stripe.create_calls) == 2  # original execute + one sweep attempt
    assert db.entitlements.find_one({"_id": ent["_id"]})["status"] == "unknown"
    assert budget(db) == 4500


def test_reconcile_runs_as_the_app_user(db, mongo_admin):
    ent = reserved_ent(db)
    stripe = FakeStripe(lose_replies=1)
    assert execute(db, ent, stripe)["status"] == "unknown"
    setup_roles_db(mongo_admin, db.name)
    app = user_client(db.name, "clawback_app", "app-pw-test")
    d = app[db.name]
    eventually(lambda: d.entitlements.count_documents({}))
    stop, ready = threading.Event(), threading.Event()
    worker = threading.Thread(target=reconcile, kwargs={"db": d, "stripe_client": stripe,
                                                       "stop": stop, "ready": ready})
    worker.start()
    try:
        assert ready.wait(10)  # change stream opened with the app role
    finally:
        stop.set()
        worker.join(10)
        app.close()
    assert db.entitlements.find_one({"_id": ent["_id"]})["status"] == "succeeded"


def test_stranded_finds_only_old_authorized_entitlements(db):
    reserved_ent(db, 1)
    assert [e["_id"] for e in stranded(db)] == ["ch_1:full"]
    assert stranded(db, older_than_s=3600) == []
    execute(db, db.entitlements.find_one({"_id": "ch_1:full"}), FakeStripe())
    assert stranded(db) == []  # no longer authorized


def test_reconcile_startup_sweep_sends_a_reserved_refund_that_never_reached_stripe(db):
    ent = reserved_ent(db)  # crash after the ledger commit: still `authorized`
    stripe = FakeStripe()
    stop, ready = threading.Event(), threading.Event()
    worker = threading.Thread(target=reconcile, kwargs={"db": db, "stripe_client": stripe, "stop": stop, "ready": ready})
    worker.start()
    try:
        assert ready.wait(10)
    finally:
        stop.set()
        worker.join(10)
    out = db.entitlements.find_one({"_id": ent["_id"]})
    assert out["status"] == "succeeded" and len(stripe.by_key) == 1
    assert [c["key"] for c in stripe.create_calls] == [ent["_id"]]
    assert budget(db) == 4500
    assert "reconcile_attempt" in types(db, ent["_id"])


def test_reconcile_periodic_sweep_recovers_one_stranded_after_startup(db):
    stripe = FakeStripe()
    stop, ready = threading.Event(), threading.Event()
    worker = threading.Thread(target=reconcile, kwargs={"db": db, "stripe_client": stripe, "stop": stop, "ready": ready,
                                                       "stranded_every_s": 0.3, "stranded_after_s": 0})
    worker.start()
    try:
        assert ready.wait(10)
        ent = reserved_ent(db)  # stranded while the worker is already running
        deadline = time.time() + 10
        while db.entitlements.find_one({"_id": ent["_id"]})["status"] == "authorized" and time.time() < deadline:
            time.sleep(0.2)
    finally:
        stop.set()
        worker.join(10)
    assert db.entitlements.find_one({"_id": ent["_id"]})["status"] == "succeeded"
    assert len(stripe.by_key) == 1
