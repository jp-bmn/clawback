"""Ledger reserve(): refund-once, budget cap and balance backstop, on a real replica set."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.db import ensure_budget_day
from helpers import DAY, budget, claim, seed_charge

# (1) same entitlement from several threads / same charge under a different id
def test_same_entitlement_concurrently_reserves_once(db):
    seed_charge(db, "ch_1")
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda i: claim(db, i, "ch_1"), range(4)))
    assert sorted(results) == ["replayed"] * 3 + ["reserved"]
    assert budget(db) == 4500
    assert db.entitlements.count_documents({}) == 1
    assert db.events.count_documents({"type": "reserved"}) == 1
    assert db.charges.find_one({"_id": "ch_1"})["refunded_cents"] == 4500
    # one more id for the same charge: unique charge_id index
    assert claim(db, 9, "ch_1", ent_id="somecard:intro_guarantee") == "replayed"
    assert db.entitlements.count_documents({}) == 1
    assert budget(db) == 4500


# (2) two $45 claims, $45 left
@pytest.mark.parametrize("round_", range(20))
def test_race_for_last_budget(db, round_):
    day = f"2026-11-{round_ + 1:02d}"
    ensure_budget_day(db, day, cap_cents=10_000)
    db.budget_days.update_one({"_id": day}, {"$set": {"reserved_cents": 5_500}})
    seed_charge(db, "ch_a")
    seed_charge(db, "ch_b")
    barrier = threading.Barrier(2)

    def go(n):
        barrier.wait()
        return claim(db, n, f"ch_{n}", day=day)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(go, ["a", "b"]))
    assert sorted(results) == ["daily_budget", "reserved"]
    assert budget(db, day) == 10_000
    assert db.entitlements.count_documents({}) == 1
    # the loser left nothing behind
    loser = "ch_a" if results[0] == "daily_budget" else "ch_b"
    assert db.charges.find_one({"_id": loser})["refunded_cents"] == 0
    assert db.events.count_documents({"type": "reserved"}) == 1


def test_reserve_rejects_non_int_amount(db):
    seed_charge(db, "ch_1")
    for bad in (45.5, 45.0, "4500", True, 0, -5):
        with pytest.raises(ValueError):
            claim(db, 1, amount=bad)
    assert db.entitlements.count_documents({}) == 0


# (7) balance backstop
def test_balance_below_full_leaves_budget_untouched(db):
    seed_charge(db, "ch_1", amount=4500, refunded=1000)
    assert claim(db, 1) == "balance_below_full"
    assert budget(db) == 0
    assert db.entitlements.count_documents({}) == 0
    assert db.events.count_documents({}) == 0
    assert db.charges.find_one({"_id": "ch_1"})["refunded_cents"] == 1000


@pytest.mark.parametrize(("changes", "reason"), [
    ({"$set": {"disputed": True}}, "disputed"),
    ({"$unset": {"disputed": ""}}, "charge_unverified"),
    ({"$set": {"amount_cents": 5_000}}, "charge_unverified"),
])
def test_reservation_rechecks_charge_after_authorization(db, changes, reason):
    seed_charge(db, "ch_1")
    db.charges.update_one({"_id": "ch_1"}, changes)
    assert claim(db, 1) == reason
    assert budget(db) == 0
    assert db.entitlements.count_documents({}) == db.events.count_documents({}) == 0
    assert db.charges.find_one({"_id": "ch_1"})["refunded_cents"] == 0


def test_unknown_charge_is_balance_below_full(db):
    assert claim(db, 1) == "balance_below_full"
    assert budget(db) == 0


def test_missing_budget_day_is_created(db):
    seed_charge(db, "ch_1")
    assert claim(db, 1, day="2031-01-01") == "reserved"
    assert db.budget_days.find_one({"_id": "2031-01-01"}) == {
        "_id": "2031-01-01", "reserved_cents": 4500, "cap_cents": 100_000}


# (8) cap never exceeded under concurrency
def test_budget_never_exceeds_cap_under_concurrency(db):
    day = "2026-10-01"
    ensure_budget_day(db, day, cap_cents=22_500)  # room for exactly five $45 refunds
    for n in range(20):
        seed_charge(db, f"ch_{n}")
    barrier = threading.Barrier(20)

    def go(n):
        barrier.wait()
        return claim(db, n, day=day)

    with ThreadPoolExecutor(20) as pool:
        results = list(pool.map(go, range(20)))
    assert results.count("reserved") == 5 and results.count("daily_budget") == 15
    assert budget(db, day) == 22_500
    assert db.entitlements.count_documents({}) == 5
    reservations = list(db.events.find({"type": "reserved"}))
    totals = sorted(r["payload"]["budget"]["reserved_cents"] for r in reservations)
    assert totals == [4500, 9000, 13500, 18000, 22500]




def test_seed_shaped_placeholder_charge_reserves(db):
    db.charges.insert_one({"_id": "placeholder_stage1_charge", "seed_key": "stage1_charge",
                           "order_id": "ORD-1001", "customer_id": "cust_harbor",
                           "amount_cents": 4500, "refunded_cents": 0, "disputed": False})
    assert claim(db, 1, "placeholder_stage1_charge") == "reserved"
    ent = db.entitlements.find_one({"_id": "placeholder_stage1_charge:full"})
    assert ent["status"] == "authorized" and ent["day"] == DAY
    assert db.events.find_one({"type": "reserved"})["payload"] == {"amount_cents": 4500, "day": DAY,
        "budget": {"_id": DAY, "reserved_cents": 4500, "cap_cents": 100000}}
