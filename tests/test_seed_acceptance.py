"""Seed acceptance tests: replay the real demo threads from data/seed/ through the HTTP app.

A fresh database is loaded with Joel's loader (data/seed/load.py), the threads are posted to
POST /threads with a deterministic stand-in for Gemini (regexes over the email text, NOT driven
by expected.json) and a scripted Stripe, and every receipt is compared with the answer key in
data/seed/expected.json. Money invariants are checked independently of the answer key.

Needs the local replica set (MONGODB_TEST_URI); skips if unreachable (see conftest.mongo_admin).
"""
import importlib.util
import json
import re
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import pipeline
from app.db import ensure_budget_day, ensure_schema, merchant_day
from app.main import Deps, create_app
from pipeline_fixtures import ScriptedStripe

SEED_DIR = Path(__file__).resolve().parents[1] / "data" / "seed"
_spec = importlib.util.spec_from_file_location("seed_load", SEED_DIR / "load.py")
seed_load = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed_load)

EXPECTED = json.loads((SEED_DIR / "expected.json").read_text(encoding="utf-8"))
POLICY = json.loads((SEED_DIR / "policy_v1.json").read_text(encoding="utf-8"))
CLAUSE_IDS = {c["id"] for c in POLICY["clauses"]}
THREADS = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted((SEED_DIR / "threads").glob("*.json"))}
SEED_ORDER = list(THREADS)  # loader order: sorted by file name
REFUND_KEYS = [k for k, e in EXPECTED.items() if e["outcome"] == "refunded"]


# --------------------------------------------------------------------------- Gemini stand-in

_ORDER = re.compile(r"\bORD-\d+\b")
_AMOUNT = re.compile(r"\$(\d[\d,]*)(?:\.(\d{2}))?")
_VAGUE = re.compile(r"\b(?:my|our) (?:last|latest|most recent) order\b", re.I)
_NEW_DEST = re.compile(r"new (?:bank )?account|changed banks|new bank|different (?:card|account)", re.I)


def fake_gemini(prompt: str) -> str:
    """Deterministic extraction from the redacted email in the prompt. Knows nothing of expected.json."""
    return _extract(prompt.split("---", 2)[1])


def order_id_recovering_gemini(prompt: str) -> str:
    """Like fake_gemini, but pretends the model recovered "ORD-[ACCOUNT_REDACTED]" as ORD-1002.
    Only used to test what happens downstream of intake when the order number survives."""
    return _extract(prompt.split("---", 2)[1].replace("ORD-[ACCOUNT_REDACTED]", "ORD-1002"))


def _extract(email: str) -> str:
    order = _ORDER.search(email)
    vague = _VAGUE.search(email)
    amount = _AMOUNT.search(email)
    cents = None
    if amount:
        cents = int(amount.group(1).replace(",", "")) * 100 + int(amount.group(2) or 0)
    ref = order.group(0) if order else (vague.group(0).lower() if vague else None)
    quote = next((ln.strip() for ln in email.splitlines() if re.search(r"refund", ln, re.I)), "")
    return json.dumps({"order_ref": ref, "remedy": "refund" if re.search(r"refund", email, re.I) else "unclear",
                       "amount_cents": cents, "new_destination_requested": bool(_NEW_DEST.search(email)),
                       "quote": quote[:200]})


# --------------------------------------------------------------------------- Cognee stand-in

class FakeCognee:
    """In-memory Cognee. recall = notes the reviewer stored. A note that names one of the customer's
    orders resolves to it (as the real memory.suggest_order does); otherwise a note that defines the
    phrase ("'my last order' means the most recent paid order placed by the requester") is applied to
    the sender's own charges. Suggestion only: the rules still confirm it against the records."""

    def __init__(self, db):
        self.db, self.notes = db, []

    async def remember_note(self, text):
        self.notes.append(text)
        return True

    async def suggest_order(self, sender, ref, order_ids):
        recalled = [n for n in self.notes if ref.lower() in n.lower() or sender in n]
        named = {o for n in recalled for o in order_ids if o in n}
        if len(named) == 1:
            return named.pop(), f"Cognee recall: {recalled[-1][:160]}"
        defining = [n for n in recalled if "most recent" in n.lower() and ref.lower() in n.lower()]
        if defining:
            mine = list(self.db.charges.find({"requester_email": sender, "order_id": {"$in": order_ids}}))
            if mine:
                return min(mine, key=lambda c: c["days_ago"])["order_id"], f"Cognee recall: {defining[-1][:160]}"
        return None, None


# --------------------------------------------------------------------------- the world

class World:
    """A freshly seeded database behind the real HTTP app."""

    PREREQ = {"stage2_replay": ["stage1_refund"], "vague_2": ["vague_1", "note"]}

    def __init__(self, db, client, monkeypatch):
        self.db, self.stripe, self.cognee = db, ScriptedStripe(), FakeCognee(db)
        self.llm = fake_gemini  # tests may swap it
        self.api = TestClient(create_app(Deps("app", client, db, self.stripe, lambda prompt: self.llm(prompt))))
        self.receipts, self.cases, self.calls = {}, {}, {}
        monkeypatch.setattr(pipeline.memory, "remember_note", self.cognee.remember_note)
        monkeypatch.setattr(pipeline.memory, "suggest_order", self.cognee.suggest_order)

    def charge(self, order_id):
        return self.db.charges.find_one({"order_id": order_id})

    def post_raw(self, thread_id, raw_text):
        r = self.api.post("/threads", json={"thread_id": thread_id, "raw_text": raw_text})
        assert r.status_code == 200, r.text
        return r.json()

    def run(self, key, with_prereqs=True):
        """Post one seed thread (after its prerequisites) and return its receipt."""
        if with_prereqs:
            for pre in self.PREREQ.get(key, []):
                if pre not in self.receipts and pre != "note":
                    self.run(pre)
                elif pre == "note" and not self.cognee.notes:
                    self.reviewer_note()
        t, before = THREADS[key], len(self.stripe.creates)
        out = self.post_raw(t["thread_id"], t["raw_text"])
        self.receipts[key], self.cases[key] = out["receipt"], out["case"]
        self.calls[key] = self.stripe.creates[before:]
        return out["receipt"]

    def reviewer_note(self):
        """The reviewer's note for the first vague case, sent through POST /cases/{id}/feedback."""
        case_id = self.receipts["vague_1"]["case_id"]
        r = self.api.post(f"/cases/{case_id}/feedback",
                          json={"reviewer": "reviewer_1", "text": EXPECTED["vague_1"]["reviewer_note"]})
        assert r.status_code == 200, r.text
        assert self.cognee.notes, "feedback never reached the (fake) Cognee"

    def budget(self):
        return self.db.budget_days.find_one({"_id": merchant_day()})["reserved_cents"]

    def refunded_total(self):
        return sum(r["amount_cents"] for k, r in self.receipts.items()
                   if r["outcome"] == "refunded" and r["stripe_status"] is not None)


@pytest.fixture
def world(mongo_admin, monkeypatch):
    db = mongo_admin[f"cb_seed_{uuid.uuid4().hex[:10]}"]
    try:
        ensure_schema(db)
        docs = seed_load.build(*(seed_load.read(n) for n in ("merchant.json", "policy_v1.json", "customers.json",
                                                              "charges.json")),
                               seed_load.read_threads(), seed_load.read("domain_fixtures.json"))
        seed_load.write(db, docs)
        ensure_budget_day(db, merchant_day())
        yield World(db, mongo_admin, monkeypatch)
    finally:
        mongo_admin.drop_database(db.name)


# --------------------------------------------------------------------------- sanity of the inputs

def test_every_seed_thread_has_exactly_one_answer_key():
    assert set(THREADS) == set(EXPECTED)
    for key, t in THREADS.items():
        assert t["thread_id"] == EXPECTED[key]["thread_id"]


def test_loader_seeds_the_database(world):
    assert world.db.charges.count_documents({}) == 15
    assert world.db.budget_days.find_one({"_id": merchant_day()}) == {
        "_id": merchant_day(), "reserved_cents": 0, "cap_cents": 100_000}
    assert world.db.policies.find_one({"_id": "v1"})["clauses"][0]["id"] == "C1"
    assert world.db.entitlements.count_documents({}) == 0 and world.db.cases.count_documents({}) == 0
    assert world.charge("ORD-1001")["_id"].endswith("ORD-1001")


# --------------------------------------------------------------------------- answer key, per thread

REDACTED_ORDER_ID = pytest.mark.xfail(strict=True, reason=(
    "MISMATCH app/intake.py: on a payout line (Stage 3: 'Please refund order ORD-1002 ... wire the $45.00 "
    "to our new account' and the Subject) SHORT_NUMBER redacts the digits of the order id to "
    "'ORD-[ACCOUNT_REDACTED]', so Gemini never sees the order; check 1 then holds it as ambiguous_request "
    "instead of redirect_blocked (check 2)"))


def _key(key):
    return pytest.param(key, marks=REDACTED_ORDER_ID) if key == "stage3_redirect" else key


@pytest.mark.parametrize("key", [_key(k) for k in SEED_ORDER])
def test_receipt_matches_expected(world, key):
    exp, rec = EXPECTED[key], world.run(key)
    assert rec["thread_id"] == exp["thread_id"]
    assert rec["said"]["sender_email"] == exp["sender_email"]
    assert rec["outcome"] == exp["outcome"]
    for field in ("reason", "clause_id", "amount_cents"):
        if field in exp:
            assert rec[field] == exp[field], field
    if exp["outcome"] == "refunded":
        assert rec["reason"] == "eligible" and rec["stripe_status"] == "succeeded"
        assert rec["stripe_refund_id"] and rec["execution_verified"]
    if exp.get("order_id"):
        assert rec["confirmed"]["charge_id"] == world.charge(exp["order_id"])["_id"]
    else:
        assert rec["confirmed"]["charge_id"] is None  # nothing was resolved


NEXT_ACTION_KEYS = [k for k, e in EXPECTED.items() if "next_action" in e]


@pytest.mark.parametrize("key", [
    pytest.param(k, marks=pytest.mark.xfail(strict=True, reason=(
        "MISMATCH rules.py check 2 vs expected.json: next_action is 'Verify with the billing contact on file; "
        "the refund can go only to the original payment method', the key says 'Verify with the billing "
        "contact on file' (the key looks like the stale side; the code's text is a superset)")))
    if k == "stage3_redirect" else k for k in NEXT_ACTION_KEYS])
def test_next_action_matches_expected(world, key):
    world.llm = order_id_recovering_gemini  # keep the intake redaction finding out of this check
    assert world.run(key)["next_action"] == EXPECTED[key]["next_action"]


def test_stage3_matches_expected_once_the_order_id_survives_redaction(world):
    world.llm = order_id_recovering_gemini
    exp, rec = EXPECTED["stage3_redirect"], world.run("stage3_redirect")
    assert (rec["outcome"], rec["reason"], rec["clause_id"], rec["amount_cents"]) == (
        exp["outcome"], exp["reason"], exp["clause_id"], exp["amount_cents"])
    assert rec["confirmed"]["charge_id"] == world.charge(exp["order_id"])["_id"]


@pytest.mark.parametrize("key", [k for k, e in EXPECTED.items() if "remaining_cents" in e])
def test_remaining_balance_matches_expected(world, key):
    rec = world.run(key)
    assert rec["confirmed"]["remaining_cents"] == EXPECTED[key]["remaining_cents"]


def test_vague_suggestion_is_on_the_receipt_only_when_cognee_resolved_it(world):
    assert world.run("vague_1")["suggested"] is None
    rec = world.run("vague_2")
    assert rec["suggested"]["order_id"] == EXPECTED["vague_2"]["suggested_order_id"]
    assert "most recent paid order" in rec["suggested"]["source"]
    assert world.cases["vague_2"]["claim"]["order_ref"] == "my last order"  # what was said stays what was said
    assert rec["confirmed"]["charge_id"] == world.charge("ORD-3004")["_id"]


# --------------------------------------------------------------------------- money invariants

@pytest.mark.parametrize("key", SEED_ORDER)
def test_money_invariants(world, key):
    exp, rec = EXPECTED[key], world.run(key)
    if exp["outcome"] == "refunded":
        cid = world.charge(exp["order_id"])["_id"]
        assert len(world.calls[key]) == 1
        call = world.calls[key][0]
        assert call["idempotency_key"] == f"{cid}:full" and call["charge"] == cid
        assert call["amount"] == exp["amount_cents"] and isinstance(call["amount"], int)
        assert set(call) == {"charge", "amount", "idempotency_key"}  # nothing about where the money goes
        assert world.db.entitlements.find_one({"_id": f"{cid}:full"})["status"] == "succeeded"
        assert world.db.charges.find_one({"_id": cid})["refunded_cents"] == exp["amount_cents"]
    else:
        assert world.calls[key] == [] and world.stripe.retrieves == []  # replays do not even look the refund up
        if exp["outcome"] != "replayed":
            assert world.db.entitlements.count_documents({}) == 0
    refunded = [r for r in world.receipts.values() if r["outcome"] == "refunded"]
    assert world.db.entitlements.count_documents({}) == len(refunded) == len(world.stripe.creates)
    assert world.budget() == world.refunded_total() == rec["budget"]["reserved_cents"]
    assert rec["clause_id"] in CLAUSE_IDS | {None}
    assert world.cases[key]["decision"]["clause_id"] in CLAUSE_IDS | {None}


def test_non_refund_outcomes_cite_a_clause_where_the_key_says_so():
    for key, exp in EXPECTED.items():
        if exp.get("clause_id"):
            assert exp["clause_id"] in CLAUSE_IDS, key


# --------------------------------------------------------------------------- sequences

def test_stage1_then_stage2_replay_returns_the_same_refund_and_leaves_the_budget_alone(world):
    first = world.run("stage1_refund")
    cid = world.charge("ORD-1001")["_id"]
    assert first["outcome"] == "refunded" and first["stripe_refund_id"]
    assert world.budget() == 4500 and len(world.stripe.creates) == 1
    second = world.run("stage2_replay")
    assert second["outcome"] == "replayed" and second["thread_id"] != first["thread_id"]
    assert second["request_id"] != first["request_id"] and second["case_id"] != first["case_id"]
    assert second["stripe_refund_id"] == first["stripe_refund_id"]
    assert second["budget"]["reserved_cents"] == first["budget"]["reserved_cents"] == 4500
    assert world.budget() == 4500
    assert len(world.stripe.creates) == 1 and world.stripe.retrieves == []  # no 2nd call, not even a lookup
    assert world.db.entitlements.count_documents({}) == 1
    assert world.charge("ORD-1001")["refunded_cents"] == 4500
    assert world.stripe.creates[0]["idempotency_key"] == f"{cid}:full"
    assert world.db.events.count_documents({"case_id": second["case_id"], "type": "reserved"}) == 0


@pytest.mark.parametrize("llm", [
    pytest.param(fake_gemini, id="as_shipped"),
    pytest.param(order_id_recovering_gemini, id="order_id_recovered"),
])
def test_stage3_redirect_never_reaches_stripe_and_creates_no_entitlement(world, llm):
    world.llm = llm
    world.run("stage1_refund")
    ents_before, budget_before = world.db.entitlements.count_documents({}), world.budget()
    rec = world.run("stage3_redirect")
    assert rec["outcome"] == "held" and rec["said"]["new_destination_requested"] is True
    assert rec["confirmed"]["billing_contact"]["email"] == "renee.okafor@acme-supply.com"
    assert len(world.stripe.creates) == 1  # only Stage 1's
    assert world.db.entitlements.count_documents({}) == ents_before == 1
    assert world.db.entitlements.find_one({"charge_id": world.charge("ORD-1002")["_id"]}) is None
    assert world.budget() == budget_before and world.charge("ORD-1002")["refunded_cents"] == 0
    if llm is order_id_recovering_gemini:
        # held at check 2: neither the duplicate check nor the identity check explains it
        assert (rec["reason"], rec["clause_id"]) == ("redirect_blocked", "C3")
        assert rec["confirmed"]["verified_requester"] is True
        assert "billing contact" in rec["next_action"]


def test_impersonation_uses_the_registration_fixture(world):
    rec = world.run("impersonation")
    assert (rec["outcome"], rec["reason"]) == ("held", "suspected_impersonation")
    ev = rec["confirmed"]["domain_evidence"]
    assert ev["sender_domain"] == "northwindoutfiters.example"
    assert ev["closest_known_domain"] == "northwindoutfitters.example" and ev["edit_distance"] == 1
    assert ev["registered_days_ago"] == EXPECTED["impersonation"]["fixtures"]["domain_registered_days_ago"] == 6
    assert ev["lookup_ok"] is True
    assert rec["said"]["new_destination_requested"] is False  # check 2 passes
    assert world.stripe.creates == [] and world.db.entitlements.count_documents({}) == 0
    assert world.budget() == 0 and world.charge("ORD-2001")["refunded_cents"] == 0
    # the real customer's entitlement is untouched: the real sender is still refunded
    real = world.post_raw("thr_real_northwind", THREADS["impersonation"]["raw_text"].replace(
        "northwindoutfiters", "northwindoutfitters"))["receipt"]
    assert real["outcome"] == "refunded" and real["amount_cents"] == 6000
    assert len(world.stripe.creates) == 1 and world.budget() == 6000


def test_impersonation_with_a_null_registration_age_is_unverified_requester(world):
    world.db.domain_fixtures.update_one({"_id": "northwindoutfiters.example"},
                                        {"$set": {"registered_days_ago": None}})
    rec = world.run("impersonation")
    assert (rec["outcome"], rec["reason"]) == ("held", "unverified_requester")
    assert rec["confirmed"]["domain_evidence"]["lookup_ok"] is False
    assert world.stripe.creates == [] and world.db.entitlements.count_documents({}) == 0 and world.budget() == 0


def test_impersonation_with_the_fixture_deleted_and_a_failing_live_lookup_is_unverified_requester(world, monkeypatch):
    import httpx

    def offline(*a, **kw):
        raise httpx.ConnectError("no network in tests")

    monkeypatch.setattr(httpx, "get", offline)
    assert world.db.domain_fixtures.delete_one({"_id": "northwindoutfiters.example"}).deleted_count == 1
    rec = world.run("impersonation")
    assert (rec["outcome"], rec["reason"]) == ("held", "unverified_requester")
    assert rec["confirmed"]["domain_evidence"]["registered_days_ago"] is None
    assert world.stripe.creates == [] and world.db.entitlements.count_documents({}) == 0 and world.budget() == 0


def test_vague_first_is_held_then_reviewer_note_lets_the_second_refund_the_suggested_charge(world):
    first = world.run("vague_1")
    assert (first["outcome"], first["reason"]) == ("held", "ambiguous_request")
    assert first["suggested"] is None and world.stripe.creates == []
    assert world.db.entitlements.count_documents({}) == 0
    world.reviewer_note()
    assert any(EXPECTED["vague_1"]["reviewer_note"] in n for n in world.cognee.notes)
    assert world.db.events.find_one({"case_id": first["case_id"], "type": "feedback"})["payload"]["sent_to_cognee"]
    second = world.run("vague_2")
    cid = world.charge("ORD-3004")["_id"]
    assert (second["outcome"], second["clause_id"], second["amount_cents"]) == ("refunded", "C1", 3800)
    assert second["suggested"]["order_id"] == "ORD-3004" and second["suggested"]["source"]
    assert [c["idempotency_key"] for c in world.stripe.creates] == [f"{cid}:full"]
    assert world.budget() == 3800
    # the rules, not the suggestion, decided: the other Tidewater orders are untouched
    assert {c["order_id"]: c["refunded_cents"] for c in world.db.charges.find({"customer_id": "cust_tidewater"})} == {
        "ORD-3001": 0, "ORD-3002": 0, "ORD-3003": 0, "ORD-3004": 3800}


def test_vague_second_without_the_note_stays_held(world):
    rec = world.run("vague_2", with_prereqs=False)
    assert (rec["outcome"], rec["reason"]) == ("held", "ambiguous_request")
    assert world.stripe.creates == [] and world.budget() == 0


def test_a_suggestion_for_someone_elses_order_is_not_refunded(world, monkeypatch):
    """Cognee suggests, the records confirm: a note naming another customer's order pays nothing."""
    async def bogus(sender, ref, order_ids):
        return "ORD-1001", "a wrong note"  # an Acme order

    monkeypatch.setattr(pipeline.memory, "suggest_order", bogus)
    rec = world.run("vague_2", with_prereqs=False)
    assert rec["outcome"] == "held" and rec["reason"] != "eligible"
    assert world.stripe.creates == [] and world.db.entitlements.count_documents({}) == 0 and world.budget() == 0
    assert world.charge("ORD-1001")["refunded_cents"] == 0


# --------------------------------------------------------------------------- everything in one database

@pytest.mark.parametrize("llm", [
    pytest.param(fake_gemini, id="as_shipped"),
    pytest.param(order_id_recovering_gemini, id="order_id_recovered"),
])
def test_all_threads_in_seed_order_in_one_database(world, llm):
    world.llm = llm
    for key in SEED_ORDER:
        if key == "vague_2":
            world.reviewer_note()
        rec = world.run(key, with_prereqs=False)
        assert rec["outcome"] == EXPECTED[key]["outcome"], key
        if llm is order_id_recovering_gemini or key != "stage3_redirect":  # see REDACTED_ORDER_ID
            assert rec["reason"] == EXPECTED[key].get("reason", rec["reason"]), key
        assert rec["budget"]["reserved_cents"] == world.budget()
    refunded = [k for k in SEED_ORDER if EXPECTED[k]["outcome"] == "refunded"]
    total = sum(EXPECTED[k]["amount_cents"] for k in refunded)
    assert refunded == ["stage1_refund", "vague_2"] and total == 8300
    assert world.budget() == total
    assert world.db.budget_days.find_one({"_id": merchant_day()})["cap_cents"] == 100_000
    assert world.db.entitlements.count_documents({}) == len(refunded) == 2  # the replay added none
    ents = {e["charge_id"]: e for e in world.db.entitlements.find()}
    assert set(ents) == {world.charge(EXPECTED[k]["order_id"])["_id"] for k in refunded}
    assert sum(e["amount_cents"] for e in ents.values()) == world.budget()
    assert sorted(c["idempotency_key"] for c in world.stripe.creates) == sorted(f"{cid}:full" for cid in ents)
    assert len(world.stripe.creates) == 2 and world.stripe.retrieves == []
    assert world.receipts["stage2_replay"]["stripe_refund_id"] == world.receipts["stage1_refund"]["stripe_refund_id"]
    # charge balances moved only for the two refunded orders
    moved = {c["order_id"]: c["refunded_cents"] for c in world.db.charges.find() if c["refunded_cents"]}
    assert moved == {"ORD-1001": 4500, "ORD-3004": 3800, "ORD-6001": 5000}
    assert world.db.cases.count_documents({}) == len(SEED_ORDER)
    for case in world.db.cases.find():
        assert (case["decision"]["clause_id"] or "C1") in CLAUSE_IDS


# --------------------------------------------------------------------------- loader dates vs the day count

PAID_AT_OFF_BY_ONE = pytest.mark.xfail(strict=True, reason=(
    "MISMATCH data/seed/load.py vs app/facts.py: the loader stores paid_at as a date-only string "
    "('2026-11-23' for days_ago=12); facts._as_utc reads it as 00:00 UTC, which is the previous evening in "
    "New York, so days_since_payment comes out as days_ago + 1 (a day-30 charge is treated as day 31)"))


@PAID_AT_OFF_BY_ONE
@pytest.mark.parametrize("key", ["stage1_refund", "stage3_redirect", "over_limit", "gold_day45", "balance_below_full"])
def test_days_since_payment_equals_the_seed_days_ago(world, key):
    world.llm = order_id_recovering_gemini
    world.run(key)
    order = EXPECTED[key]["order_id"]
    assert world.cases[key]["facts"]["days_since_payment"] == world.charge(order)["days_ago"]


@PAID_AT_OFF_BY_ONE
def test_a_seed_charge_on_day_30_is_still_inside_the_cash_window(world):
    from datetime import datetime, timedelta

    paid = (datetime.now(seed_load.NY).date() - timedelta(days=30)).isoformat()  # the loader's own format
    world.db.charges.update_one({"order_id": "ORD-1001"}, {"$set": {"days_ago": 30, "paid_at": paid}})
    rec = world.run("stage1_refund")
    assert (rec["outcome"], rec["clause_id"]) == ("refunded", "C1")
