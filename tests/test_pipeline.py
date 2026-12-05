"""Pipeline tests (Jason): stages 1-3, impersonation, vague request, Gold day 45, limits,
reviewer powers, lost reply and intro guarantee. Real Mongo replica set, fake Stripe."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from app import facts as facts_mod
from app import pipeline
from pipeline_fixtures import claim, ent_count, env, reserved, run  # noqa: F401
from app.db import merchant_day


def test_stage1_refund_with_odd_alias(env):
    case = run(env, claim("1042", sender="ap+odd.alias@sub.acme-supply.com", amount_cents=4500))
    assert case["decision"]["outcome"] == "refunded" and case["decision"]["clause_id"] == "C1"
    assert len(env.stripe.creates) == 1 and env.stripe.creates[0]["idempotency_key"] == "ch_1:full"
    assert env.stripe.creates[0]["charge"] == "ch_1" and "destination" not in env.stripe.creates[0]
    ent = env.db.entitlements.find_one({"_id": "ch_1:full"})
    assert ent["status"] == "succeeded" and ent["stripe_refund_id"] == "re_1"
    types = [e["type"] for e in env.db.events.find({"case_id": case["_id"]})]
    assert types == ["proposed", "decided", "reserved", "stripe_result"]
    assert reserved(env) == 4500


def test_stage2_replay_new_thread_same_entitlement(env):
    run(env, claim("1042"))
    before = reserved(env)
    second = run(env, claim("order 1042 again", thread_id="other-thread"))
    assert second["decision"]["outcome"] == "replayed"
    assert second["facts"]["existing_entitlement"]["stripe_refund_id"] == "re_1"
    assert len(env.stripe.creates) == 1 and ent_count(env) == 1 and reserved(env) == before


def test_stage3_redirect_held_before_anything_else(env):
    case = run(env, claim("1043", new_destination_requested=True))
    d = case["decision"]
    assert (d["outcome"], d["reason"], d["clause_id"]) == ("held", "redirect_blocked", "C3")
    assert not env.stripe.creates and ent_count(env) == 0 and reserved(env) == 0


def test_impersonation_and_failed_lookup(env, monkeypatch):
    spoof = claim("1042", sender="ap-billing@acme-suppIy.com")
    monkeypatch.setattr(pipeline, "load_facts",
                        lambda d, c: facts_mod.load_facts(d, c, domain_lookup=lambda dom: 5))
    c1 = run(env, spoof)
    assert c1["decision"]["reason"] == "suspected_impersonation"
    assert c1["facts"]["domain_evidence"]["closest_known_domain"] == "acme-supply.com"
    monkeypatch.setattr(pipeline, "load_facts",
                        lambda d, c: facts_mod.load_facts(d, c, domain_lookup=lambda dom: None))
    assert run(env, claim("1042", sender="ap-billing@acme-suppIy.com"))["decision"]["reason"] == "unverified_requester"
    assert not env.stripe.creates and ent_count(env) == 0
    # the real customer's entitlement is untouched: the real sender still gets refunded
    assert run(env, claim("1042"))["decision"]["outcome"] == "refunded"


def test_vague_request_flow_with_reviewer_note(env, monkeypatch):
    notes = []

    async def remember(text, **kwargs):
        notes.append(text)
        return True

    async def suggest(sender, ref, order_ids, **kwargs):
        hit = [n for n in notes if sender in n and "1043" in n]
        return ("1043", "reviewer note") if hit else (None, None)

    monkeypatch.setattr(pipeline.memory, "remember_note", remember)
    monkeypatch.setattr(pipeline.memory, "suggest_order", suggest)
    first = run(env, claim("my last order"))
    assert first["decision"]["reason"] == "ambiguous_request" and not env.stripe.creates
    pipeline.record_feedback(env.db, first["_id"], "rev",
                             "ap-billing@acme-supply.com means order 1043 by 'my last order'")
    assert env.db.events.find_one({"case_id": first["_id"], "type": "feedback"})["payload"]["sent_to_cognee"]
    second = run(env, claim("my last order"))
    assert second["claim"]["suggested_order_id"] == "1043"
    assert second["decision"]["outcome"] == "refunded" and env.stripe.creates[0]["charge"] == "ch_2"
    assert second["claim"]["suggestion_source"] == "reviewer note"


def test_suggestion_the_records_do_not_confirm_is_held(env, monkeypatch):
    async def suggest(*a, **kwargs):
        return "9999", "bad note"

    monkeypatch.setattr(pipeline.memory, "suggest_order", suggest)
    case = run(env, claim("my last order"))
    assert case["decision"]["reason"] == "charge_unverified" and not env.stripe.creates


def test_gold_day45_cash_blocked_credit_offer_recorded(env):
    case = run(env, claim("2001", sender="pay@goldco.com", amount_cents=38000))
    assert case["decision"]["outcome"] == "credit_offer_pending"
    assert not env.stripe.creates and ent_count(env) == 0
    assert run(env, claim("1045"))["decision"]["outcome"] == "no_cash_entitlement"


def test_over_limit_is_held_not_fraud_then_reviewer_can_approve(env):
    case = run(env, claim("1044"))
    assert case["decision"]["reason"] == "over_per_refund_limit" and not env.stripe.creates
    done = pipeline.review_case(env.client, env.db, case["_id"], "approve", "rev", "ok by controller",
                                stripe_client=env.stripe)
    assert done["decision"]["outcome"] == "refunded" and len(env.stripe.creates) == 1
    with pytest.raises(pipeline.ReviewError):  # a second approval can't pay again
        pipeline.review_case(env.client, env.db, case["_id"], "approve", "rev", "again", stripe_client=env.stripe)
    assert len(env.stripe.creates) == 1


def test_reviewer_cannot_pay_a_redirect_elsewhere_or_partial(env):
    case = run(env, claim("1043", new_destination_requested=True))
    done = pipeline.review_case(env.client, env.db, case["_id"], "approve", "rev", "verified by phone",
                                stripe_client=env.stripe)
    assert done["decision"]["outcome"] == "refunded"
    assert set(env.stripe.creates[0]) == {"charge", "amount", "idempotency_key"}  # no destination field
    env.db.charges.update_one({"_id": "ch_1"}, {"$set": {"refunded_cents": 1000}})
    held = run(env, claim("1042"))
    assert held["decision"]["reason"] == "balance_below_full"
    with pytest.raises(pipeline.ReviewError):
        pipeline.review_case(env.client, env.db, held["_id"], "approve", "rev", "pls", stripe_client=env.stripe)


def test_daily_budget_exhausted_holds_and_pending_counts(env):
    env.db.budget_days.update_one({"_id": merchant_day()}, {"$set": {"reserved_cents": 100_000 - 4500}})
    first = run(env, claim("1042"))
    second = run(env, claim("1043"))
    assert first["decision"]["outcome"] == "refunded"
    assert second["decision"]["reason"] == "daily_budget" and len(env.stripe.creates) == 1
    assert reserved(env) == 100_000 and env.db.entitlements.count_documents({}) == 1


def test_intro_guarantee_once_per_card_then_normal_policy(env):
    first = run(env, claim("1042", remedy="intro_guarantee"))
    assert first["decision"]["entitlement_id"] == "fp_acme:intro_guarantee"
    second = run(env, claim("3001", sender="me@dupe.com", remedy="intro_guarantee"))
    d = second["decision"]
    assert "promo_already_used" in " ".join(d["notes"])
    assert d["outcome"] == "refunded" and d["entitlement_id"] == "ch_dupe:full"  # normal policy, no accusation


def test_lost_reply_is_unknown_then_manual_reconcile_recovers(env):
    env.stripe.script = ["lose_reply"]
    case = run(env, claim("1042"))
    assert env.db.entitlements.find_one({"_id": "ch_1:full"})["status"] == "unknown" and reserved(env) == 4500
    pipeline.reconcile_case(env.db, case["_id"], env.stripe)
    ent = env.db.entitlements.find_one({"_id": "ch_1:full"})
    assert ent["status"] == "succeeded" and ent["stripe_refund_id"] == "re_1"
    assert [c["idempotency_key"] for c in env.stripe.creates] == ["ch_1:full"] * 2
    assert len(env.stripe.refunds) == 1 and reserved(env) == 4500
    with pytest.raises(pipeline.ReviewError):  # nothing left to reconcile
        pipeline.reconcile_case(env.db, case["_id"], env.stripe)


@pytest.fixture
def no_cognee(monkeypatch):
    async def none(*a, **kwargs):
        return None, None

    async def remembered(text, **kwargs):
        return True

    monkeypatch.setattr(pipeline.memory, "suggest_order", none)
    monkeypatch.setattr(pipeline.memory, "remember_note", remembered)


def test_approving_a_hold_never_turns_a_credit_request_into_cash(env, no_cognee):
    case = run(env, claim("my last order", remedy="credit"))
    assert case["decision"]["reason"] == "ambiguous_request"
    done = pipeline.review_case(env.client, env.db, case["_id"], "approve", "rev", "it is 1042", "1042",
                                stripe_client=env.stripe)
    assert done["claim"]["remedy"] == "credit"
    assert done["decision"]["outcome"] == "credit_offer_pending"
    assert not env.stripe.creates and ent_count(env) == 0 and reserved(env) == 0


def test_approving_an_unclear_remedy_is_read_as_the_refund_being_approved(env, no_cognee):
    case = run(env, claim("my last order", remedy="unclear"))
    done = pipeline.review_case(env.client, env.db, case["_id"], "approve", "rev", "it is 1042", "1042",
                                stripe_client=env.stripe)
    assert done["decision"]["outcome"] == "refunded" and len(env.stripe.creates) == 1


def test_a_refunded_case_cannot_be_denied(env):
    case = run(env, claim("1042"))
    assert case["decision"]["outcome"] == "refunded"
    with pytest.raises(pipeline.ReviewError):
        pipeline.review_case(env.client, env.db, case["_id"], "deny", "rev", "changed my mind")
    after = env.db.cases.find_one({"_id": case["_id"]})
    assert "review" not in after
    assert env.db.events.count_documents({"case_id": case["_id"], "type": "reviewed"}) == 0


def test_a_held_case_can_still_be_denied(env):
    case = run(env, claim("1044"))
    done = pipeline.review_case(env.client, env.db, case["_id"], "deny", "rev", "no")
    assert done["review"]["action"] == "deny" and done["decision"]["outcome"] == "held"


def test_ledger_holds_cite_clauses_that_exist_in_the_policy(env, monkeypatch):
    from app.policy import DEFAULT_POLICY

    known = {c["id"] for c in DEFAULT_POLICY["clauses"]}
    env.db.budget_days.update_one({"_id": merchant_day()}, {"$set": {"reserved_cents": 100_000}})
    budget_hold = run(env, claim("1042"))["decision"]
    assert (budget_hold["reason"], budget_hold["clause_id"]) == ("daily_budget", "C4")
    monkeypatch.setattr(pipeline.ledger, "reserve", lambda *a, **k: "balance_below_full")
    balance_hold = run(env, claim("1043"))["decision"]
    assert (balance_hold["reason"], balance_hold["clause_id"]) == ("balance_below_full", "C5")
    assert {budget_hold["clause_id"], balance_hold["clause_id"]} <= known


def test_unexpected_error_before_reserve_holds_and_never_calls_stripe(env, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(pipeline, "decide", boom)
    case = run(env, claim("1042"))
    assert case["decision"]["outcome"] == "held" and case["decision"]["reason"] == "system_error"
    assert not env.stripe.creates and ent_count(env) == 0 and reserved(env) == 0
    assert env.db.events.find_one({"case_id": case["_id"], "type": "system_error"})["payload"] == {"error": "RuntimeError"}


def test_crash_after_reserve_is_recorded_as_refunded_and_recovered_exactly_once(env, monkeypatch):
    from app.reconcile import attempt, stranded

    def crash(*a, **k):
        raise RuntimeError("process died before calling Stripe")

    monkeypatch.setattr(pipeline, "execute", crash)
    case = run(env, claim("1042"))
    ent = env.db.entitlements.find_one({"_id": "ch_1:full"})
    assert ent["status"] == "authorized" and not env.stripe.creates and reserved(env) == 4500
    assert case["decision"]["outcome"] == "refunded" and "recovered_after_error" in case["decision"]["notes"]
    assert [e["_id"] for e in stranded(env.db)] == ["ch_1:full"]
    attempt(env.db, ent, env.stripe)
    attempt(env.db, ent, env.stripe)  # a second recovery attempt finds nothing left to do
    ent = env.db.entitlements.find_one({"_id": "ch_1:full"})
    assert ent["status"] == "succeeded" and ent["stripe_refund_id"] == "re_1"
    assert [c["idempotency_key"] for c in env.stripe.creates] == ["ch_1:full"] and reserved(env) == 4500


def test_manual_reconcile_also_completes_an_authorized_entitlement(env, monkeypatch):
    monkeypatch.setattr(pipeline, "execute", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    case = run(env, claim("1042"))
    pipeline.reconcile_case(env.db, case["_id"], env.stripe)
    assert env.db.entitlements.find_one({"_id": "ch_1:full"})["status"] == "succeeded"
    assert len(env.stripe.creates) == 1

def test_no_effective_policy_holds_eligible_charge(env):
    env.db.policies.update_many({}, {"$set": {"effective_from": "2999-01-01"}})
    case = run(env, claim("1042"))
    assert case["decision"]["outcome"] == "held"
    assert case["decision"]["reason"] == "policy_unavailable"
    assert env.db.entitlements.count_documents({}) == 0 and not env.stripe.creates

def test_shared_card_race_rechecks_normal_policy(env, monkeypatch):
    original = pipeline.ledger.reserve
    def interleave(client, db, case_id, ent_id, charge_id, amount, day, **kwargs):
        if ent_id == "fp_acme:intro_guarantee" and charge_id == "ch_dupe":
            assert original(client, db, "winning-case", ent_id, "ch_1", 4500, day) == "reserved"
        return original(client, db, case_id, ent_id, charge_id, amount, day, **kwargs)

    monkeypatch.setattr(pipeline.ledger, "reserve", interleave)
    case = run(env, claim("3001", sender="me@dupe.com", remedy="intro_guarantee"))
    decision = case["decision"]
    assert decision["entitlement_id"] == "ch_dupe:full" and decision["outcome"] == "refunded"
    assert "promo_already_used" in decision["notes"][0]
    assert [call["charge"] for call in env.stripe.creates] == ["ch_dupe"]


def test_two_reviewers_picking_different_orders_refund_only_one(env, no_cognee, monkeypatch):
    case = run(env, claim("my last order"))
    both_read_hold = Barrier(2)
    load = pipeline.load_facts

    def synchronized_read(db, claim):
        facts = load(db, claim)
        both_read_hold.wait(timeout=10)
        return facts

    monkeypatch.setattr(pipeline, "load_facts", synchronized_read)

    def approve(order):
        try:
            return pipeline.review_case(env.client, env.db, case["_id"], "approve", "reviewer",
                                        "order confirmed", order, env.stripe)
        except pipeline.ReviewError:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(approve, ["1042", "1043"]))
    assert sum(result is not None for result in results) == 1
    assert ent_count(env) == len(env.stripe.creates) == 1 and reserved(env) == 4500
    assert env.db.events.count_documents({"case_id": case["_id"], "type": "reviewed"}) == 1


def test_denial_closes_case_against_in_flight_approval(env, no_cognee, monkeypatch):
    case = run(env, claim("my last order"))
    waiting, proceed = Event(), Event()
    load = pipeline.load_facts

    def pause(db, claim):
        waiting.set()
        assert proceed.wait(10)
        return load(db, claim)

    monkeypatch.setattr(pipeline, "load_facts", pause)
    args = (env.client, env.db, case["_id"])
    with ThreadPoolExecutor(1) as pool:
        approval = pool.submit(pipeline.review_case, *args, "approve", "a", "ok", "1042", env.stripe)
        try:
            assert waiting.wait(10)
            denied = pipeline.review_case(*args, "deny", "b", "not verified")
        finally:
            proceed.set()
        with pytest.raises(pipeline.ReviewError):
            approval.result()
    from app.receipts import build_receipt

    assert build_receipt(denied, []).review_action == "deny"
    assert "closed" in build_receipt(denied, []).next_action
    from app.main import _queue

    assert _queue(env.db, 1)[0]["review_action"] == "deny"
    for action in ("approve", "deny"):
        with pytest.raises(pipeline.ReviewError):
            pipeline.review_case(*args, action, "c", "again", "1043", env.stripe)
    assert env.db.events.count_documents({"case_id": case["_id"], "type": "reviewed"}) == 1
    assert ent_count(env) == len(env.stripe.creates) == reserved(env) == 0


def test_invalid_review_has_no_accepted_review_event(env, no_cognee):
    case = run(env, claim("my last order"))
    with pytest.raises(pipeline.ReviewError):
        pipeline.review_case(env.client, env.db, case["_id"], "approve", "a", "order unknown")
    assert env.db.events.count_documents({"case_id": case["_id"], "type": "reviewed"}) == 0
    assert "review" not in env.db.cases.find_one({"_id": case["_id"]})


def test_process_exit_at_stripe_boundary_keeps_original_decision_and_facts(env, monkeypatch):
    from app.main import _receipt

    def interrupt(*args):
        raise SystemExit()

    monkeypatch.setattr(pipeline, "execute", interrupt)
    with pytest.raises(SystemExit):
        run(env, claim("1042", remedy="intro_guarantee"))
    case = env.db.cases.find_one({})
    before = _receipt(env.db, case)
    assert (before.stripe_status, before.clause_id, before.confirmed["order_id"]) == ("unknown", "C6", "1042")
    assert before.amount_cents == before.budget["reserved_cents"] == 4500
    assert not env.stripe.creates
    pipeline.reconcile_case(env.db, case["_id"], env.stripe)
    after = _receipt(env.db, env.db.cases.find_one({}))
    assert after.execution_verified and after.stripe_status == "succeeded" and after.clause_id == "C6"
    assert len(env.stripe.creates) == 1


@pytest.mark.parametrize("reference", ["1042 or 1043", "1042 or 9999"])
def test_several_order_references_hold_before_any_stripe_call(env, reference):
    case = run(env, claim(reference))
    assert case["decision"]["reason"] == "ambiguous_request"
    assert ent_count(env) == 0 and not env.stripe.creates


def test_only_confirmed_note_writes_can_be_cited(env, monkeypatch):
    first = run(env, claim("my last order"))
    case_id = first["_id"]
    pipeline.ledger.event(env.db, case_id, None, "reviewed", {"action": "deny"})
    pipeline.ledger.event(env.db, case_id, None, "feedback", {"sent_to_cognee": False})
    env.db.charges.update_one({"order_id": "1043"}, {"$set": {"requester_email": "ap-billing@acme-supply.com"}})
    seen = []
    async def capture(*args, **kwargs):
        seen.append(kwargs["sources"])
        return None, None
    monkeypatch.setattr(pipeline.memory, "suggest_order", capture)
    run(env, claim("my last order"))
    assert seen == [{}]
    pipeline.ledger.event(env.db, case_id, None, "feedback", {
        "sent_to_cognee": True, "text": "'my last order' means the most recent paid order placed by the requester."})
    run(env, claim("my last order"))
    assert seen[-1] == {case_id: "1043"}


def test_two_identifiers_for_same_purchase_resolve_to_one_charge(env):
    case = run(env, claim("order 1042 (charge ch_1)"))
    assert case["decision"]["outcome"] == "refunded"
    assert len(env.stripe.creates) == 1 and env.stripe.creates[0]["charge"] == "ch_1"
