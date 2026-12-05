"""Extra pure tests for app/rules.decide (checks 1-8, overrides, boundaries). No database.

The seed-based demo cases live in tests/test_rules.py."""
import pytest

from app.models import Claim
from app.policy import DEFAULT_POLICY
from app.rules import decide


def claim(**kw):
    base = dict(request_id="r1", thread_id="t1", order_ref="ORD-1001", remedy="refund")
    return Claim(**{**base, **kw})


def facts(amount=5_000, days=3, tier="standard", refunded=0, **kw):
    f = {
        "today": "2026-12-05",
        "verified_requester": True,
        "requester_customer_id": "cus_a",
        "customer": {"_id": "cus_a", "tier": tier, "card_fingerprint": "fp_1"},
        "charge": {
            "_id": "ch_1", "order_id": "ORD-1001", "customer_id": "cus_a",
            "amount_cents": amount, "refunded_cents": refunded, "disputed": False,
            "paid_at": "2026-11-01T12:00:00Z",
        },
        "order_resolution": "direct",
        "days_since_payment": days,
        "existing_entitlement": None,
        "intro_entitlement": None,
        "domain_evidence": None,
    }
    f.update(kw)
    return f


def run(c=None, f=None, overrides=frozenset()):
    return decide(c or claim(), f or facts(), DEFAULT_POLICY, overrides)


def test_eligible():
    d = run()
    assert (d.outcome, d.reason, d.clause_id) == ("refunded", "eligible", "C1")
    assert d.entitlement_id == "ch_1:full" and d.amount_cents == 5_000
    assert d.next_action is None and d.policy_version == "v1"


# 1
def test_digit_in_order_ref_or_suggestion_names_an_order():
    f = facts(charge=None, days_since_payment=None)
    assert run(claim(order_ref="order #ORD-0000"), f).reason == "charge_unverified"
    assert run(claim(order_ref=None, suggested_order_id="ORD-7"), f).reason == "charge_unverified"
    assert run(claim(order_ref=None), f).reason == "ambiguous_request"


def test_optional_facts_keys_may_be_absent():
    f = facts()
    for key in ("intro_entitlement", "domain_evidence", "existing_entitlement"):
        f.pop(key)
    assert run(f=f).outcome == "refunded"


def test_unclear_remedy_held():
    d = run(claim(remedy="unclear"))
    assert (d.outcome, d.reason) == ("held", "ambiguous_request")
    assert "reviewer" in d.next_action.lower() and d.amount_cents == 5_000


def test_vague_request_held_ambiguous():
    f = facts(charge=None, customer=None, days_since_payment=None, order_resolution="none")
    d = run(claim(order_ref="my last order"), f)
    assert (d.outcome, d.reason, d.amount_cents) == ("held", "ambiguous_request", 0)


def test_vague_with_unresolved_suggestion_is_charge_unverified():
    f = facts(charge=None, days_since_payment=None, order_resolution="suggested")
    d = run(claim(order_ref="my last order", suggested_order_id="ORD-999"), f)
    assert (d.outcome, d.reason, d.amount_cents) == ("held", "charge_unverified", 0)
    assert d.next_action == "Check the charge in Stripe"


# 2
def test_redirect_blocked():
    d = run(claim(new_destination_requested=True))
    assert (d.outcome, d.reason, d.clause_id) == ("held", "redirect_blocked", "C3")
    assert "original payment method" in d.next_action


def test_redirect_from_unverified_sender_is_redirect_not_identity():
    d = run(claim(new_destination_requested=True), facts(verified_requester=False))
    assert d.reason == "redirect_blocked"


def test_ambiguity_precedes_redirect():
    d = run(claim(remedy="unclear", new_destination_requested=True))
    assert d.reason == "ambiguous_request"


# 3
def evidence(**kw):
    e = dict(sender_domain="acme-suply.com", closest_known_domain="acme-supply.com",
             edit_distance=1, registered_days_ago=4, lookup_ok=True)
    e.update(kw)
    return e


@pytest.mark.parametrize("ev", [
    evidence(), evidence(edit_distance=2), evidence(registered_days_ago=30),
])
def test_suspected_impersonation(ev):
    d = run(f=facts(verified_requester=False, domain_evidence=ev))
    assert (d.outcome, d.reason, d.clause_id) == ("held", "suspected_impersonation", None)
    assert d.next_action == "Verify with the billing contact on file"


@pytest.mark.parametrize("ev", [
    None,
    evidence(registered_days_ago=None, lookup_ok=False),
    evidence(registered_days_ago=5, lookup_ok=False),
    evidence(registered_days_ago=31),
    evidence(edit_distance=3),
    evidence(edit_distance=0),
    evidence(edit_distance=None, closest_known_domain=None),
])
def test_unverified_requester(ev):
    d = run(f=facts(verified_requester=False, domain_evidence=ev))
    assert (d.outcome, d.reason, d.clause_id) == ("held", "unverified_requester", None)


def test_odd_alias_from_verified_sender_not_held():
    c = claim(sender_email="ap+billing.test@sub.acme-supply.com")
    assert run(c).outcome == "refunded"


# 4
def test_charge_missing():
    d = run(f=facts(charge=None, days_since_payment=None))
    assert d.reason == "charge_unverified" and d.amount_cents == 0


def test_charge_unpaid():
    assert run(f=facts(days=None)).reason == "charge_unverified"


def test_charge_in_future():
    assert run(f=facts(days=-1)).reason == "charge_unverified"


def test_charge_not_owned_by_customer():
    f = facts()
    f["charge"]["customer_id"] = "cus_b"
    assert run(f=f).reason == "charge_unverified"


@pytest.mark.parametrize("field", ["amount_cents", "refunded_cents", "disputed"])
def test_missing_charge_state_holds_cash(field):
    f = facts()
    del f["charge"][field]
    decision = run(f=f)
    assert (decision.outcome, decision.reason) == ("held", "charge_unverified")


@pytest.mark.parametrize(("field", "value"), [
    ("amount_cents", 0), ("amount_cents", -1), ("amount_cents", 0.5),
    ("amount_cents", True), ("refunded_cents", -1), ("refunded_cents", 5_001),
    ("refunded_cents", False), ("refunded_cents", 0.0), ("refunded_cents", None),
    ("disputed", 0), ("disputed", "false"), ("disputed", None),
])
def test_invalid_charge_state_holds_cash(field, value):
    f = facts()
    f["charge"][field] = value
    decision = run(f=f)
    assert (decision.outcome, decision.reason) == ("held", "charge_unverified")


def test_replay_uses_existing_decision_when_refunded_balance_is_missing():
    f = facts(existing_entitlement={"_id": "ch_1:full", "amount_cents": 5_000})
    del f["charge"]["refunded_cents"]
    assert run(f=f).outcome == "replayed"


def test_disputed():
    f = facts()
    f["charge"]["disputed"] = True
    d = run(f=f)
    assert (d.outcome, d.reason) == ("held", "disputed")
    assert d.next_action == "Check the charge in Stripe"


# 5
def test_replay_returns_existing_entitlement_even_outside_window():
    ex = {"_id": "ch_1:full", "charge_id": "ch_1", "amount_cents": 5_000}
    d = run(f=facts(days=45, existing_entitlement=ex))
    assert (d.outcome, d.reason, d.clause_id) == ("replayed", "replayed", None)
    assert d.entitlement_id == "ch_1:full" and d.amount_cents == 5_000 and d.next_action is None


def test_replay_amount_from_entitlement():
    ex = {"_id": "fp_1:intro_guarantee", "charge_id": "ch_1", "amount_cents": 4_000}
    d = run(f=facts(existing_entitlement=ex))
    assert d.entitlement_id == "fp_1:intro_guarantee" and d.amount_cents == 4_000


def test_intro_guarantee_unused():
    d = run(claim(remedy="intro_guarantee"))
    assert (d.outcome, d.reason) == ("refunded", "eligible_intro_guarantee")
    assert d.entitlement_id == "fp_1:intro_guarantee" and d.notes == []


def test_intro_guarantee_already_used_is_normal_refund_with_note():
    f = facts(intro_entitlement={"_id": "fp_1:intro_guarantee", "charge_id": "ch_0"})
    d = run(claim(remedy="intro_guarantee"), f)
    assert (d.outcome, d.reason, d.entitlement_id) == ("refunded", "eligible", "ch_1:full")
    assert any(n.startswith("promo_already_used") for n in d.notes)


def test_intro_guarantee_used_but_outside_window_still_evaluated_normally():
    f = facts(days=45, intro_entitlement={"_id": "fp_1:intro_guarantee"})
    d = run(claim(remedy="intro_guarantee"), f)
    assert d.outcome == "no_cash_entitlement" and "promo_already_used: C6 limits the intro guarantee to once per payment card" in d.notes


def test_intro_guarantee_without_fingerprint():
    f = facts()
    f["customer"].pop("card_fingerprint")
    d = run(claim(remedy="intro_guarantee"), f)
    assert (d.reason, d.entitlement_id) == ("eligible", "ch_1:full")
    assert "no_card_fingerprint" in d.notes


# 6
@pytest.mark.parametrize("days,tier,outcome,reason", [
    (0, "standard", "refunded", "eligible"),
    (30, "standard", "refunded", "eligible"),
    (31, "standard", "no_cash_entitlement", "outside_cash_window"),
    (45, "standard", "no_cash_entitlement", "outside_cash_window"),
    (31, "gold", "credit_offer_pending", "gold_credit_window"),
    (60, "gold", "credit_offer_pending", "gold_credit_window"),
    (61, "gold", "no_cash_entitlement", "outside_cash_window"),
])
def test_windows(days, tier, outcome, reason):
    d = run(f=facts(days=days, tier=tier))
    assert (d.outcome, d.reason) == (outcome, reason)
    assert d.entitlement_id is None or d.outcome == "refunded"


def test_gold_380_day_45_refund_request_never_cash():
    d = run(f=facts(amount=38_000, days=45, tier="gold"))
    assert d.outcome == "credit_offer_pending" and d.clause_id == "C2"
    assert d.next_action == "Reviewer decides on the credit offer"
    assert d.entitlement_id is None and d.amount_cents == 38_000


def test_non_gold_day_45_cites_cash_30():
    d = run(f=facts(days=45))
    assert d.outcome == "no_cash_entitlement" and d.clause_id == "C1"


def test_credit_remedy_in_cash_window_is_credit_offer_not_cash():
    d = run(claim(remedy="credit"))
    assert d.outcome == "credit_offer_pending" and d.entitlement_id is None


def test_credit_remedy_outside_window_non_gold_no_cash():
    assert run(claim(remedy="credit"), facts(days=45)).outcome == "no_cash_entitlement"


# 7
def test_balance_below_full():
    d = run(f=facts(refunded=1))
    assert (d.outcome, d.reason, d.clause_id) == ("held", "balance_below_full", "C5")
    assert d.next_action == "Review; no automatic partial refunds"


def test_partial_amount_not_automatic():
    d = run(claim(amount_cents=2_000))
    assert (d.outcome, d.reason, d.clause_id) == ("held", "partial_not_automatic", "C5")


def test_matching_amount_ok():
    assert run(claim(amount_cents=5_000)).outcome == "refunded"


# 8
def test_cap_boundary():
    assert run(f=facts(amount=20_000)).outcome == "refunded"
    d = run(f=facts(amount=20_001))
    assert (d.outcome, d.reason, d.clause_id) == ("held", "over_per_refund_limit", "C4")
    assert d.next_action == "Review"


def test_every_clause_cited_exists_in_the_policy():
    known = {c["id"] for c in DEFAULT_POLICY["clauses"]}
    cases = [run(), run(f=facts(refunded=1)), run(claim(amount_cents=2_000)), run(f=facts(amount=20_001)),
             run(claim(new_destination_requested=True)), run(f=facts(days=45)),
             run(f=facts(days=45, tier="gold"))]
    cited = {d.clause_id for d in cases if d.clause_id}
    assert cited and cited <= known, cited - known


# overrides
def test_override_order():
    c = claim(order_ref="my last order")
    assert run(c).reason == "ambiguous_request"
    assert run(c, overrides=frozenset({"order"})).outcome == "refunded"


def test_unclear_needs_order_override():
    c = claim(remedy="unclear")
    assert run(c, overrides=frozenset({"identity", "limit", "destination"})).reason == "ambiguous_request"
    assert run(c, overrides=frozenset({"order"})).outcome == "refunded"


def test_override_destination():
    c = claim(new_destination_requested=True)
    assert run(c, overrides=frozenset({"destination"})).outcome == "refunded"


def test_override_identity():
    f = facts(verified_requester=False)
    assert run(f=f).reason == "unverified_requester"
    assert run(f=f, overrides=frozenset({"identity"})).outcome == "refunded"


def test_override_limit():
    f = facts(amount=30_000)
    assert run(f=f).reason == "over_per_refund_limit"
    assert run(f=f, overrides=frozenset({"limit"})).outcome == "refunded"


def test_overrides_never_skip_checks_4_to_7():
    allv = frozenset({"order", "destination", "identity", "limit"})
    f = facts(charge=None, days_since_payment=None)
    assert run(f=f, overrides=allv).reason == "charge_unverified"
    f = facts(); f["charge"]["disputed"] = True
    assert run(f=f, overrides=allv).reason == "disputed"
    ex = {"_id": "ch_1:full", "amount_cents": 5_000}
    assert run(f=facts(existing_entitlement=ex), overrides=allv).outcome == "replayed"
    assert run(f=facts(days=45), overrides=allv).outcome == "no_cash_entitlement"
    assert run(f=facts(refunded=1), overrides=allv).reason == "balance_below_full"
    assert run(claim(amount_cents=1), overrides=allv).reason == "partial_not_automatic"


def test_decide_does_not_mutate_inputs():
    f = facts(); before = repr(f)
    run(f=f)
    assert repr(f) == before


@pytest.mark.parametrize(("missing", "remedy"), [
    ("C1", "refund"), ("C3", "refund"), ("C4", "refund"), ("C5", "refund"),
    ("C6", "intro_guarantee"), ("C2", "credit"),
])
def test_missing_governing_clause_never_authorizes_cash_or_credit(missing, remedy):
    policy = {**DEFAULT_POLICY, "clauses": [c for c in DEFAULT_POLICY["clauses"] if c["id"] != missing]}
    decision = decide(claim(remedy=remedy), facts(), policy)
    assert decision.reason == "policy_unavailable" and decision.entitlement_id is None
