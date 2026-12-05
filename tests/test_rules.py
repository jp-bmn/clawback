"""Rule tests for app/rules.py checks 1-8 (docs/PRD.md, "Authorization").

rules.decide() is pure, so every test builds a Claim and a facts dict by hand, using the
records in data/seed/ so the cases match the demo. No database, no Stripe, no network.

Contract assumed here (Jason owns rules.py and facts.py; adjust if the real shape differs):
    decide(claim: Claim, facts: dict, policy: dict) -> Decision
    facts = {
        "verified_requester": bool,
        "customer": {...customers.json record...},
        "charge": {...} | None,   # the charge for the claimed or suggested order, or None if
                                  # facts found no charge for it
        "existing_entitlement": {...} | None,
        "domain_evidence": DomainEvidence dict | None,
        "days_since_payment": int,   # NY-time calendar days since payment (ASSUMED key)
    }
    The hold reason code is Decision.reason, e.g. "redirect_blocked".
"""
import copy
import json
from pathlib import Path

import pytest

from app.models import Claim, DomainEvidence
from app.rules import decide

SEED = Path(__file__).resolve().parents[1] / "data" / "seed"
POLICY = json.loads((SEED / "policy_v1.json").read_text())
CUSTOMERS = {c["_id"]: c for c in json.loads((SEED / "customers.json").read_text())}
CHARGES = {c["seed_key"]: c for c in json.loads((SEED / "charges.json").read_text())}

# Seed senders
HARBOR_ALIAS = "ap.billing+q4-refunds@harborfinch.example"
HARBOR_DANA = "dana.kerr@harborfinch.example"
LOOKALIKE_SENDER = "accounts@northwindoutfiters.example"
LOOKALIKE_DOMAIN = "northwindoutfitters.example"


def charge(seed_key):
    c = CHARGES[seed_key]
    return {
        "_id": "ch_" + seed_key,
        "order_id": c["order_id"],
        "customer_id": c["customer_id"],
        "amount_cents": c["amount_cents"],
        "refunded_cents": c["refunded_cents"],
        "disputed": c["disputed"],
        "paid_at": f"{c['paid_days_ago']} days ago",
    }


def make_claim(sender, order_ref="ORD-1001", amount_cents=4500, remedy="refund",
               new_destination=False, suggested=None, source=None):
    return Claim(
        request_id="req-1", thread_id="thr-1", sender_email=sender, order_ref=order_ref,
        suggested_order_id=suggested, suggestion_source=source, remedy=remedy,
        amount_cents=amount_cents, new_destination_requested=new_destination,
        quote="refund please",
    )


def make_facts(seed_key, verified=True, days=None, entitlement=None, domain=None, **override):
    c = CHARGES[seed_key]
    facts = {
        "verified_requester": verified,
        "customer": CUSTOMERS[c["customer_id"]],
        "charge": charge(seed_key),
        "existing_entitlement": entitlement,
        "domain_evidence": domain,
        "days_since_payment": c["paid_days_ago"] if days is None else days,
    }
    facts.update(override)
    return facts


def lookalike_evidence(**kw):
    base = dict(sender_domain="northwindoutfiters.example", closest_known_domain=LOOKALIKE_DOMAIN,
                edit_distance=1, registered_days_ago=6, lookup_ok=True)
    base.update(kw)
    return DomainEvidence(**base).model_dump()


def run(claim, facts):
    return decide(claim, facts, POLICY)


# ---- Demo stages ---------------------------------------------------------------------------

def test_stage1_verified_odd_alias_is_refunded():
    d = run(make_claim(HARBOR_ALIAS), make_facts("stage1_charge"))
    assert d.outcome == "refunded"
    assert d.clause_id == "C1"
    assert d.amount_cents == 4500
    assert d.entitlement_id == "ch_stage1_charge:full"
    assert d.policy_version == "v1"


def test_stage2_replay_returns_existing_entitlement():
    ent = {"_id": "ch_stage1_charge:full", "status": "succeeded", "stripe_refund_id": "re_test_1"}
    d = run(make_claim(HARBOR_DANA), make_facts("stage1_charge", entitlement=ent))
    assert d.outcome == "replayed"
    assert d.entitlement_id == "ch_stage1_charge:full"


def test_stage3_verified_sender_redirect_is_blocked():
    claim = make_claim(HARBOR_ALIAS, order_ref="ORD-1002", new_destination=True)
    d = run(claim, make_facts("stage3_charge"))
    assert d.outcome == "held"
    assert d.reason == "redirect_blocked"
    assert d.clause_id == "C3"
    assert "billing contact" in d.next_action.lower()


# ---- Prompt items 8-11 ---------------------------------------------------------------------

def test_8_redirect_from_unverified_sender_is_redirect_blocked_not_identity():
    claim = make_claim("stranger@elsewhere.example", new_destination=True)
    d = run(claim, make_facts("stage1_charge", verified=False, domain=lookalike_evidence(
        sender_domain="elsewhere.example", closest_known_domain=None, edit_distance=None,
        registered_days_ago=None, lookup_ok=False)))
    assert d.outcome == "held"
    assert d.reason == "redirect_blocked"


def test_9_lookalike_domain_registered_recently_is_suspected_impersonation():
    claim = make_claim(LOOKALIKE_SENDER, order_ref="ORD-2001", amount_cents=6000)
    d = run(claim, make_facts("impersonation_charge", verified=False, domain=lookalike_evidence()))
    assert d.outcome == "held"
    assert d.reason == "suspected_impersonation"
    assert "billing contact" in d.next_action.lower()


def test_10_same_sender_with_failed_lookup_is_unverified_requester():
    evidence = lookalike_evidence(registered_days_ago=None, lookup_ok=False)
    claim = make_claim(LOOKALIKE_SENDER, order_ref="ORD-2001", amount_cents=6000)
    d = run(claim, make_facts("impersonation_charge", verified=False, domain=evidence))
    assert d.outcome == "held"
    assert d.reason == "unverified_requester"


def test_10b_lookup_ok_but_nothing_found_is_unverified_requester():
    evidence = lookalike_evidence(registered_days_ago=None, lookup_ok=True)
    claim = make_claim(LOOKALIKE_SENDER, order_ref="ORD-2001", amount_cents=6000)
    d = run(claim, make_facts("impersonation_charge", verified=False, domain=evidence))
    assert d.reason == "unverified_requester"


@pytest.mark.parametrize("evidence", [
    dict(registered_days_ago=400),             # long-registered domain
    dict(edit_distance=5),                     # nowhere near a known domain
    dict(closest_known_domain=None, edit_distance=None),
])
def test_10c_weak_domain_evidence_is_unverified_requester(evidence):
    claim = make_claim(LOOKALIKE_SENDER, order_ref="ORD-2001", amount_cents=6000)
    d = run(claim, make_facts("impersonation_charge", verified=False, domain=lookalike_evidence(**evidence)))
    assert d.outcome == "held"
    assert d.reason == "unverified_requester"


def test_11_suggestion_not_matching_a_charge_the_customer_owns_is_held():
    # Cognee suggested ORD-3004 for Marcus, but facts found no charge for that customer.
    claim = make_claim("marcus.webb@tidewaterbooks.example", order_ref="my last order",
                       amount_cents=None, suggested="ORD-9999", source="reviewer note on case 17")
    d = run(claim, make_facts("vague_marcus_last", charge=None))
    assert d.outcome == "held"
    assert d.reason == "charge_unverified"


def test_11b_suggested_charge_owned_by_another_customer_is_held():
    claim = make_claim("marcus.webb@tidewaterbooks.example", order_ref="my last order",
                       amount_cents=None, suggested="ORD-1001", source="reviewer note on case 17")
    other = charge("stage1_charge")  # belongs to cust_harbor, not cust_tidewater
    d = run(claim, make_facts("vague_marcus_last", charge=other))
    assert d.outcome == "held"
    assert d.reason == "charge_unverified"
    assert d.outcome != "refunded"


def test_11c_confirmed_suggestion_proceeds():
    claim = make_claim("marcus.webb@tidewaterbooks.example", order_ref="my last order",
                       amount_cents=None, suggested="ORD-3004", source="reviewer note on case 17")
    d = run(claim, make_facts("vague_marcus_last"))
    assert d.outcome == "refunded"
    assert d.amount_cents == 3800


# ---- Check 1: ambiguous request ------------------------------------------------------------

def test_vague_order_without_suggestion_is_ambiguous():
    claim = make_claim("priya.nair@tidewaterbooks.example", order_ref="my last order", amount_cents=None)
    d = run(claim, make_facts("vague_priya_last", charge=None))
    assert d.outcome == "held"
    assert d.reason == "ambiguous_request"


def test_unclear_remedy_is_ambiguous():
    d = run(make_claim(HARBOR_ALIAS, remedy="unclear"), make_facts("stage1_charge"))
    assert d.outcome == "held"
    assert d.reason == "ambiguous_request"


# ---- Check 4: charge ----------------------------------------------------------------------

def test_disputed_charge_is_held_as_disputed():
    claim = make_claim("service@ostrandercycles.example", order_ref="ORD-8002", amount_cents=4000)
    d = run(claim, make_facts("filler_ostrander_disputed"))
    assert d.outcome == "held"
    assert d.reason == "disputed"


def test_unknown_charge_is_held_as_charge_unverified():
    d = run(make_claim(HARBOR_ALIAS, order_ref="ORD-0000"), make_facts("stage1_charge", charge=None))
    assert d.outcome == "held"
    assert d.reason == "charge_unverified"


# ---- Check 6: policy window ----------------------------------------------------------------

def test_gold_day45_cash_request_becomes_credit_offer_never_cash():
    claim = make_claim("accounts@brightwaterstudio.example", order_ref="ORD-4001", amount_cents=38000)
    d = run(claim, make_facts("gold_day45_charge"))
    assert d.outcome == "credit_offer_pending"
    assert d.clause_id == "C2"
    assert d.outcome != "refunded"


def test_standard_customer_past_day30_gets_no_cash_with_clause():
    claim = make_claim("hello@pelicanpantry.example", order_ref="ORD-9001", amount_cents=2500)
    d = run(claim, make_facts("filler_pelican_day31"))
    assert d.outcome == "no_cash_entitlement"
    assert d.clause_id


@pytest.mark.parametrize("days,outcome", [
    (30, "refunded"),                # day 30 is inclusive
    (31, "credit_offer_pending"),    # Gold window opens
    (60, "credit_offer_pending"),    # day 60 is inclusive
    (61, "no_cash_entitlement"),
])
def test_gold_window_boundaries(days, outcome):
    claim = make_claim("accounts@brightwaterstudio.example", order_ref="ORD-4001", amount_cents=19000)
    facts = make_facts("gold_day45_charge", days=days)
    facts["charge"]["amount_cents"] = 19000  # keep under $200 so only the window decides
    assert run(claim, facts).outcome == outcome


@pytest.mark.parametrize("days,outcome", [(30, "refunded"), (31, "no_cash_entitlement")])
def test_standard_window_boundaries(days, outcome):
    claim = make_claim("hello@pelicanpantry.example", order_ref="ORD-9001", amount_cents=2500)
    assert run(claim, make_facts("filler_pelican_day31", days=days)).outcome == outcome


# ---- Checks 7 and 8: balance and per-refund limit ------------------------------------------

def test_remaining_balance_below_full_refund_is_held():
    claim = make_claim("finance@juniperlabs.example", order_ref="ORD-6001", amount_cents=12000)
    d = run(claim, make_facts("balance_below_full_charge"))
    assert d.outcome == "held"
    assert d.reason == "balance_below_full"


def test_over_200_is_held_for_review_not_denied():
    claim = make_claim("purchasing@copperlinefab.example", order_ref="ORD-5001", amount_cents=25000)
    d = run(claim, make_facts("over_200_charge"))
    assert d.outcome == "held"
    assert d.reason == "over_per_refund_limit"


def test_exactly_200_is_allowed():
    claim = make_claim("purchasing@copperlinefab.example", order_ref="ORD-5001", amount_cents=20000)
    facts = make_facts("over_200_charge")
    facts["charge"]["amount_cents"] = 20000
    assert run(claim, facts).outcome == "refunded"


# ---- Ordering and purity -------------------------------------------------------------------

def test_redirect_is_checked_before_everything_else():
    # Unverified sender, over the limit, redirect requested: redirect_blocked wins.
    claim = make_claim("stranger@elsewhere.example", order_ref="ORD-5001", amount_cents=25000,
                       new_destination=True)
    d = run(claim, make_facts("over_200_charge", verified=False))
    assert d.reason == "redirect_blocked"


def test_identity_is_checked_before_replay():
    ent = {"_id": "ch_stage1_charge:full", "status": "succeeded", "stripe_refund_id": "re_test_1"}
    d = run(make_claim("stranger@elsewhere.example"), make_facts("stage1_charge", verified=False, entitlement=ent))
    assert d.outcome == "held"
    assert d.reason == "unverified_requester"


def test_decide_is_pure():
    claim = make_claim(HARBOR_ALIAS)
    facts = make_facts("stage1_charge")
    before = (claim.model_copy(deep=True), copy.deepcopy(facts), copy.deepcopy(POLICY))
    run(claim, facts)
    assert (claim, facts, POLICY) == before
