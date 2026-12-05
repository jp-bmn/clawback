"""facts.load_facts against a real MongoDB (throwaway database per test)."""
import os
import uuid
from datetime import datetime, timezone

import pytest
from pymongo import MongoClient
from pymongo.errors import PyMongoError

from app.facts import levenshtein, load_facts
from app.models import Claim

URI = os.environ.get(
    "MONGODB_TEST_URI", "mongodb://dev:devpass@127.0.0.1:27017/?authSource=admin&replicaSet=rs0"
)
NOW = datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)  # 10:00 in New York


@pytest.fixture
def db():
    client = MongoClient(URI, serverSelectionTimeoutMS=1500)
    try:
        client.admin.command("ping")
    except PyMongoError:
        client.close()
        pytest.skip("MongoDB not reachable")
    database = client[f"clawback_test_{uuid.uuid4().hex[:12]}"]
    database.customers.insert_many([
        {"_id": "cus_a", "tier": "gold", "card_fingerprint": "fp_a",
         "verified_requesters": ["Ap@acme-supply.com", "ops@acme-supply.com"],
         "known_domains": ["acme-supply.com"]},
        {"_id": "cus_b", "tier": "standard", "card_fingerprint": "fp_b",
         "verified_requesters": ["bob@bolt.io"], "known_domains": ["bolt.io"]},
        {"_id": "cus_c", "tier": "standard", "verified_requesters": ["cy@cedar.example"],
         "known_domains": ["cedar.example"],
         "billing_contact": {"name": "Cy", "email": "cy@cedar.example"}},  # no card_fingerprint
    ])
    database.charges.insert_many([
        {"_id": "ch_a1", "order_id": "ORD-1001", "customer_id": "cus_a", "amount_cents": 12_000,
         "refunded_cents": 0, "disputed": False,
         "paid_at": datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)},
        {"_id": "ch_b1", "order_id": "ORD-2001", "customer_id": "cus_b", "amount_cents": 3_000,
         "refunded_cents": 0, "disputed": False,
         "paid_at": datetime(2026, 11, 20, 12, 0)},
        {"_id": "ch_c1", "order_id": "ORD-3001", "customer_id": "cus_c", "amount_cents": 900,
         "refunded_cents": 0, "disputed": False, "paid_at": NOW},
    ])
    yield database
    client.drop_database(database.name)
    client.close()


def claim(**kw):
    base = dict(request_id="r1", thread_id="t1", sender_email="ap@acme-supply.com",
                order_ref="ORD-1001", remedy="refund")
    return Claim(**{**base, **kw})


def no_lookup(_domain):
    raise AssertionError("lookup should not be needed")


def test_levenshtein():
    assert levenshtein("", "abc") == 3
    assert levenshtein("acme-supply.com", "acme-supply.com") == 0
    assert levenshtein("acme-supply.com", "acme-suply.com") == 1
    assert levenshtein("kitten", "sitting") == 3


def test_direct_resolve_by_order_id_verified_case_insensitive(db):
    f = load_facts(db, claim(order_ref="Please refund order #ORD-1001, thanks"), NOW)
    assert f["order_resolution"] == "direct" and "order_named" not in f
    assert f["charge"]["_id"] == "ch_a1" and f["customer"]["_id"] == "cus_a"
    assert f["verified_requester"] is True and f["requester_customer_id"] == "cus_a"
    assert f["today"] == "2026-12-05" and f["days_since_payment"] == 4
    assert f["existing_entitlement"] is None and f["domain_evidence"] is None


def test_order_ref_forms_and_case(db):
    for ref in ("#ORD-1001", "order ORD-1001.", "ord-1001", "ORD-1001"):
        assert load_facts(db, claim(order_ref=ref), NOW)["charge"]["_id"] == "ch_a1", ref


def test_direct_resolve_by_stripe_charge_id_and_raw_ref(db):
    assert load_facts(db, claim(order_ref="ch_a1"), NOW)["charge"]["_id"] == "ch_a1"
    db.charges.insert_one({"_id": "ch_x", "order_id": "no digits ok?", "customer_id": "cus_a",
                           "amount_cents": 1, "refunded_cents": 0, "disputed": False,
                           "paid_at": NOW})
    assert load_facts(db, claim(order_ref="no digits ok?"), NOW)["charge"]["_id"] == "ch_x"


def test_suggested_resolve(db):
    f = load_facts(db, claim(order_ref="my last order", suggested_order_id="ORD-1001"), NOW)
    assert f["order_resolution"] == "suggested" and f["charge"]["_id"] == "ch_a1"


def test_unresolved_suggestion(db):
    f = load_facts(db, claim(order_ref="my last order", suggested_order_id="ORD-9999"), NOW)
    assert f["order_resolution"] == "suggested"
    assert f["charge"] is None and f["days_since_payment"] is None
    assert f["customer"]["_id"] == "cus_a" and f["verified_requester"] is True


def test_vague_order_resolves_nothing(db):
    f = load_facts(db, claim(order_ref="my last order"), NOW)
    assert f["order_resolution"] == "none" and f["charge"] is None
    assert load_facts(db, claim(order_ref=None), NOW)["order_resolution"] == "none"


def test_direct_takes_precedence_over_suggestion(db):
    f = load_facts(db, claim(order_ref="ORD-1001", suggested_order_id="ORD-2001"), NOW)
    assert f["order_resolution"] == "direct" and f["charge"]["_id"] == "ch_a1"


def test_cross_account_email_is_not_verified(db):
    f = load_facts(db, claim(order_ref="ORD-2001"), NOW, domain_lookup=lambda d: None)
    assert f["verified_requester"] is False
    assert f["requester_customer_id"] == "cus_a" and f["customer"]["_id"] == "cus_b"
    assert f["domain_evidence"] is not None


def test_unknown_sender_unverified(db):
    f = load_facts(db, claim(sender_email="stranger@evil.example"), NOW,
                   domain_lookup=lambda d: None)
    assert f["verified_requester"] is False and f["requester_customer_id"] is None
    assert f["customer"]["_id"] == "cus_a"  # charge owner


def test_portal_channel(db):
    c = claim(channel="portal", customer_id="cus_a", sender_email=None)
    f = load_facts(db, c, NOW)
    assert f["verified_requester"] is True and f["domain_evidence"] is None
    f = load_facts(db, claim(channel="portal", customer_id="cus_a", sender_email=None,
                             order_ref="ORD-2001"), NOW)
    assert f["verified_requester"] is False and f["domain_evidence"] is None
    f = load_facts(db, claim(channel="portal", customer_id="cus_nope", sender_email=None), NOW)
    assert f["verified_requester"] is False and f["requester_customer_id"] is None


def test_existing_entitlement_by_charge_any_id_form(db):
    db.entitlements.insert_one({"_id": "fp_a:intro_guarantee", "charge_id": "ch_a1",
                                "amount_cents": 12_000, "status": "succeeded"})
    f = load_facts(db, claim(), NOW)
    assert f["existing_entitlement"]["_id"] == "fp_a:intro_guarantee"
    assert f["intro_entitlement"]["_id"] == "fp_a:intro_guarantee"


def test_intro_entitlement_lookup_by_fingerprint(db):
    db.entitlements.insert_one({"_id": "fp_a:intro_guarantee", "charge_id": "ch_other",
                                "amount_cents": 1, "status": "succeeded"})
    f = load_facts(db, claim(), NOW)
    assert f["existing_entitlement"] is None
    assert f["intro_entitlement"]["charge_id"] == "ch_other"
    assert load_facts(db, claim(order_ref="ORD-2001", sender_email="bob@bolt.io"),
                      NOW)["intro_entitlement"] is None


def test_customer_without_card_fingerprint(db):
    f = load_facts(db, claim(order_ref="ORD-3001", sender_email="cy@cedar.example"), NOW)
    assert f["verified_requester"] is True and f["intro_entitlement"] is None
    assert f["customer"]["billing_contact"]["name"] == "Cy"


def test_days_since_payment_new_york_midnight(db):
    paid = datetime(2026, 11, 5, 3, 0, tzinfo=timezone.utc)  # Nov 4 22:00 NY (EST)
    db.charges.update_one({"_id": "ch_a1"}, {"$set": {"paid_at": paid}})
    before = load_facts(db, claim(), datetime(2026, 12, 5, 4, 59, tzinfo=timezone.utc))
    after = load_facts(db, claim(), datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc))
    assert before["today"] == "2026-12-04" and before["days_since_payment"] == 30
    assert after["today"] == "2026-12-05" and after["days_since_payment"] == 31


def test_date_only_paid_at_is_a_new_york_date(db):
    # data/seed/load.py stores paid_at as "YYYY-MM-DD" (the New York date of payment).
    for paid, days in (("2026-11-05", 30), ("2026-12-05", 0), ("2026-10-06", 60)):
        db.charges.update_one({"_id": "ch_a1"}, {"$set": {"paid_at": paid}})
        assert load_facts(db, claim(), NOW)["days_since_payment"] == days


def test_seed_loader_charges_age_exactly_days_ago(db):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "data" / "seed" / "load.py"
    spec = importlib.util.spec_from_file_location("seed_load", path)
    seed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed)
    docs = seed.build(*(seed.read(n) for n in ("merchant.json", "policy_v1.json", "customers.json", "charges.json")),
                      seed.read_threads(), seed.read("domain_fixtures.json"))["charges"]
    db.charges.delete_many({})
    db.charges.insert_many(docs)
    for d in docs:
        c = Claim(request_id="r", thread_id="t", channel="portal", customer_id=d["customer_id"],
                  order_ref=d["order_id"], remedy="refund")
        assert load_facts(db, c)["days_since_payment"] == d["days_ago"], d["order_id"]


def test_naive_paid_at_is_utc(db):
    # ch_b1 paid_at 2026-11-20 12:00 naive -> UTC; 15 days before 2026-12-05
    f = load_facts(db, claim(order_ref="ORD-2001", sender_email="bob@bolt.io"), NOW)
    assert f["days_since_payment"] == 15


def test_unpaid_charge_days_none(db):
    db.charges.update_one({"_id": "ch_a1"}, {"$set": {"paid_at": None}})
    assert load_facts(db, claim(), NOW)["days_since_payment"] is None


def test_domain_evidence_lookup_returns_age(db):
    seen = []
    f = load_facts(db, claim(sender_email="ap@acme-suply.com"), NOW,
                   domain_lookup=lambda d: seen.append(d) or 5)
    assert seen == ["acme-suply.com"]
    assert f["verified_requester"] is False
    assert f["domain_evidence"] == {
        "sender_domain": "acme-suply.com", "closest_known_domain": "acme-supply.com",
        "edit_distance": 1, "registered_days_ago": 5, "lookup_ok": True,
    }


def test_domain_evidence_lookup_none_or_raises(db):
    c = claim(sender_email="ap@acme-suply.com")
    ev = load_facts(db, c, NOW, domain_lookup=lambda d: None)["domain_evidence"]
    assert ev["registered_days_ago"] is None and ev["lookup_ok"] is False
    assert ev["edit_distance"] == 1

    def boom(_d):
        raise TimeoutError("rdap down")

    ev = load_facts(db, c, NOW, domain_lookup=boom)["domain_evidence"]
    assert ev["registered_days_ago"] is None and ev["lookup_ok"] is False


def test_domain_evidence_closest_wins_and_same_domain_is_not_evidence(db):
    ev = load_facts(db, claim(sender_email="x@bolt.co"), NOW,
                    domain_lookup=lambda d: 400)["domain_evidence"]
    assert ev["closest_known_domain"] == "bolt.io" and ev["edit_distance"] == 1
    # same domain as a known one but not a verified requester: distance 0 is not evidence
    ev = load_facts(db, claim(sender_email="new.person@acme-supply.com"), NOW,
                    domain_lookup=lambda d: 400)["domain_evidence"]
    assert ev["closest_known_domain"] == "bolt.io" and ev["edit_distance"] > 2


def test_default_lookup_reads_domain_fixtures_collection(db):
    db.domain_fixtures.insert_many([
        {"_id": "acme-suply.com", "registered_days_ago": 3},
        {"_id": "other-suply.com", "registered_days_ago": None},
    ])
    ev = load_facts(db, claim(sender_email="ap@acme-suply.com"), NOW)["domain_evidence"]
    assert ev["registered_days_ago"] == 3 and ev["lookup_ok"] is True
    ev = load_facts(db, claim(sender_email="ap@other-suply.com"), NOW)["domain_evidence"]
    assert ev["registered_days_ago"] is None and ev["lookup_ok"] is False


def test_injected_lookup_overrides_fixture(db):
    db.domain_fixtures.insert_one({"_id": "acme-suply.com", "registered_days_ago": 3})
    ev = load_facts(db, claim(sender_email="ap@acme-suply.com"), NOW,
                    domain_lookup=lambda d: 99)["domain_evidence"]
    assert ev["registered_days_ago"] == 99


def test_rdap_fallback_when_no_fixture(db, monkeypatch):
    import httpx

    class Resp:
        def raise_for_status(self): pass
        def json(self):
            return {"events": [{"eventAction": "registration", "eventDate": "2026-11-25T00:00:00Z"}]}

    monkeypatch.setattr(httpx, "get", lambda url, **kw: Resp())
    ev = load_facts(db, claim(sender_email="ap@acme-suply.com"), NOW)["domain_evidence"]
    assert ev["registered_days_ago"] == 10 and ev["lookup_ok"] is True

    def down(url, **kw):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "get", down)
    ev = load_facts(db, claim(sender_email="ap@acme-suply.com"), NOW)["domain_evidence"]
    assert ev["registered_days_ago"] is None and ev["lookup_ok"] is False


def test_facts_feed_rules_end_to_end(db):
    from app.policy import DEFAULT_POLICY
    from app.rules import decide

    f = load_facts(db, claim(), NOW)
    d = decide(claim(), f, DEFAULT_POLICY)
    assert (d.outcome, d.amount_cents, d.entitlement_id) == ("refunded", 12_000, "ch_a1:full")
