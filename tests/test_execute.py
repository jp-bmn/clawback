"""execute(): Stripe refund with a mocked Stripe, status mapping, budget release on failed."""
import pytest

from app.execute import execute
from helpers import FakeStripe, budget, claim, reserved_ent, types

# Stripe accepts, reply lost -> unknown -> same-key retry returns the original refund
def test_lost_reply_then_retry_same_key(db):
    ent = reserved_ent(db)
    stripe = FakeStripe(lose_replies=1)
    out = execute(db, ent, stripe)
    assert out["status"] == "unknown" and "stripe_refund_id" not in out
    assert "stripe_unreachable" in types(db, ent["_id"])
    assert db.events.find_one({"type": "stripe_unreachable"})["payload"] == {"error": "APIConnectionError"}
    assert budget(db) == 4500  # reservation kept
    assert len(stripe.by_key) == 1

    out = execute(db, out, stripe)
    assert out["status"] == "succeeded"
    assert out["stripe_refund_id"] == stripe.by_key[ent["_id"]]["id"]
    assert [c["key"] for c in stripe.create_calls] == [ent["_id"], ent["_id"]]
    assert len(stripe.by_key) == 1  # one refund object in Stripe
    assert budget(db) == 4500
    assert db.events.find_one({"type": "stripe_result"})["payload"]["status"] == "succeeded"


def test_first_attempt_sends_charge_amount_and_entitlement_id_as_key(db):
    ent = reserved_ent(db)
    stripe = FakeStripe()
    assert execute(db, ent, stripe)["status"] == "succeeded"
    assert stripe.create_calls == [{"charge": "ch_1", "amount": 4500, "key": "ch_1:full"}]


def test_execute_without_api_key_is_unknown_not_an_exception(db, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    ent = reserved_ent(db)
    out = execute(db, ent)
    assert out["status"] == "unknown"
    assert db.events.find_one({"type": "stripe_unreachable"})["payload"]["error"] == "_MissingKey"


@pytest.mark.parametrize("key", ["sk_live_abc123", "rk_live_abc123", "pk_test_abc123", "abc123"])
def test_non_test_mode_key_is_refused_before_any_stripe_call(db, monkeypatch, key):
    import stripe

    monkeypatch.setenv("STRIPE_SECRET_KEY", key)
    monkeypatch.setattr(stripe.Refund, "create", lambda **kw: pytest.fail("Stripe was called"))
    monkeypatch.setattr(stripe, "api_key", None)
    ent = reserved_ent(db)
    out = execute(db, ent)
    assert out["status"] == "unknown" and stripe.api_key is None
    assert db.events.find_one({"type": "stripe_unreachable"})["payload"]["error"] == "_NotTestKey"
    assert key not in str(list(db.events.find()))


def test_test_mode_key_is_used(db, monkeypatch):
    import stripe

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_abc123")
    monkeypatch.setattr(stripe, "api_key", None)
    monkeypatch.setattr(stripe.Refund, "create", lambda **kw: type("R", (), {"id": "re_1", "status": "succeeded"})())
    assert execute(db, reserved_ent(db))["status"] == "succeeded"
    assert stripe.api_key == "sk_test_abc123"


def test_any_stripe_exception_becomes_unknown(db):
    ent = reserved_ent(db)

    class Boom:
        class Refund:
            @staticmethod
            def create(**kw):
                raise TimeoutError("slow")

    out = execute(db, ent, Boom)
    assert out["status"] == "unknown"
    assert db.events.find_one({"type": "stripe_unreachable"})["payload"] == {"error": "TimeoutError"}


# failed refund releases budget; entitlement stays so the charge is replayed
def test_failed_releases_budget_and_blocks_new_reservation(db):
    ent = reserved_ent(db)
    stripe = FakeStripe(status="failed")
    out = execute(db, ent, stripe)
    assert out["status"] == "failed" and out["stripe_refund_id"] == "re_1"
    assert budget(db) == 0
    assert db.charges.find_one({"_id": "ch_1"})["refunded_cents"] == 0
    released = list(db.events.find({"type": "budget_released"}))
    assert len(released) == 1 and released[0]["payload"]["amount_cents"] == 4500
    assert claim(db, 2, "ch_1") == "replayed"
    assert budget(db) == 0
    assert execute(db, out, stripe)["status"] == "failed"
    assert len(stripe.create_calls) == 1 and stripe.retrieve_calls == []
    assert db.events.count_documents({"type": "budget_released"}) == 1


def test_failed_after_unknown_releases_once(db):
    ent = reserved_ent(db)
    execute(db, ent, FakeStripe(lose_replies=1))
    stripe = FakeStripe(status="failed")
    out = execute(db, ent, stripe)  # stale doc: execute reads the current status itself
    assert out["status"] == "failed"
    assert budget(db) == 0
    execute(db, ent, stripe)
    assert budget(db) == 0 and db.events.count_documents({"type": "budget_released"}) == 1


# unexpected status
@pytest.mark.parametrize("raw", ["requires_action", "canceled", None])
def test_unexpected_status_is_unknown_with_raw_in_event(db, raw):
    ent = reserved_ent(db)
    out = execute(db, ent, FakeStripe(status=raw))
    assert out["status"] == "unknown"
    assert out["stripe_refund_id"] == "re_1"
    payload = db.events.find_one({"type": "stripe_result"})["payload"]
    assert payload == {"status": "unknown", "raw_status": raw, "refund_id": "re_1"}
    assert budget(db) == 4500


def test_still_unknown_retry_does_not_rewrite_document(db):
    ent = reserved_ent(db)
    stripe = FakeStripe(status="requires_action")
    first = execute(db, ent, stripe)
    with db.entitlements.watch(max_await_time_ms=200) as stream:
        second = execute(db, first, stripe)
        assert stream.try_next() is None
    assert first == second
    assert stripe.retrieve_calls == ["re_1"]  # known refund id: retrieve, never create again
    assert len(stripe.create_calls) == 1


def test_pending_then_succeeded_via_retrieve(db):
    ent = reserved_ent(db)
    stripe = FakeStripe(status="pending")
    assert execute(db, ent, stripe)["status"] == "pending"
    stripe.by_key[ent["_id"]]["status"] = "succeeded"
    out = execute(db, ent, stripe)
    assert out["status"] == "succeeded" and out["stripe_refund_id"] == "re_1"
    assert len(stripe.create_calls) == 1


# already-succeeded entitlement never reaches Stripe
def test_execute_on_succeeded_does_not_call_stripe(db):
    ent = reserved_ent(db)
    db.entitlements.update_one({"_id": ent["_id"]}, {"$set": {"status": "succeeded",
                                                              "stripe_refund_id": "re_9"}})
    stripe = FakeStripe()
    out = execute(db, ent, stripe)  # `ent` is stale (authorized); the db status wins
    assert out["status"] == "succeeded"
    assert stripe.create_calls == [] and stripe.retrieve_calls == []
    assert db.events.count_documents({}) == 1  # just `reserved`


def test_concurrent_execute_makes_one_refund_and_releases_once(db):
    from concurrent.futures import ThreadPoolExecutor

    for status, expected_budget in (("failed", 0), ("succeeded", 4500)):
        db.events.delete_many({})
        db.entitlements.delete_many({})
        db.charges.delete_many({})
        db.budget_days.update_one({"_id": "2026-12-05"}, {"$set": {"reserved_cents": 0}})
        ent = reserved_ent(db)
        stripe = FakeStripe(status=status)
        with ThreadPoolExecutor(4) as pool:
            outs = list(pool.map(lambda _: execute(db, ent, stripe), range(4)))
        assert {o["status"] for o in outs} == {status}
        assert len(stripe.by_key) == 1
        assert {c["key"] for c in stripe.create_calls} == {ent["_id"]}
        assert budget(db) == expected_budget
        assert db.events.count_documents({"type": "budget_released"}) == (status == "failed")


@pytest.mark.parametrize("terminal", ["succeeded", "failed"])
def test_late_timeout_preserves_terminal_state_for_original_and_replay(db, terminal):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.main import _receipt, _queue_rows

    ent = reserved_ent(db)
    waiting, proceed = Event(), Event()

    class Delayed:
        class Refund:
            @staticmethod
            def create(**kwargs):
                waiting.set()
                assert proceed.wait(10)
                raise TimeoutError()

    with ThreadPoolExecutor(1) as pool:
        late = pool.submit(execute, db, ent, Delayed)
        try:
            assert waiting.wait(10)
            assert execute(db, ent, FakeStripe(status=terminal))["status"] == terminal
        finally:
            proceed.set()
        assert late.result()["status"] == terminal

    assert db.events.find_one({"type": "stripe_unreachable"})["payload"]["accepted"] is False
    assert budget(db) == (0 if terminal == "failed" else 4500)
    cases = [{"_id": cid, "decision": {"entitlement_id": ent["_id"], "outcome": outcome}}
             for cid, outcome in ((ent["case_id"], "refunded"), ("other", "replayed"))]
    assert [row["stripe_status"] for row in _queue_rows(db, cases)] == [terminal, terminal]
    for case in cases:
        receipt = _receipt(db, case)
        assert (receipt.stripe_status, receipt.stripe_refund_id) == (terminal, "re_1")
