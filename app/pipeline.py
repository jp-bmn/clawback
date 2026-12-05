"""Pipeline: the fixed path from Claim to receipt. Owner: Jason.

interpret (intake/memory, Joel) -> facts -> rules (checks 1-8) -> ledger (check 9) -> execute.
Only this path reaches Stripe, and only after `rules.decide` says the case is cleared and
`ledger.reserve` has committed. Gemini and Cognee never see credentials.
"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from datetime import datetime, timezone
from statistics import median

from app import ledger, memory
from app.db import ensure_budget_day, merchant_day
from app.execute import execute
from app.facts import load_facts
from app.models import Claim, Decision
from app.reconcile import attempt
from app.rules import decide

# Hold reasons a reviewer may approve, and which single rule each approval waives.
# Charge, replay, window and balance checks (4-7) and the daily cap are never waived.
APPROVABLE = {
    "ambiguous_request": {"order"},
    "charge_unverified": {"order"},
    "redirect_blocked": {"destination"},
    "unverified_requester": {"identity"},
    "suspected_impersonation": {"identity"},
    "over_per_refund_limit": {"limit"},
    "daily_budget": set(),
}


class ReviewError(Exception):
    """The reviewer action is not allowed (maps to HTTP 409)."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def load_policy(db) -> dict | None:
    return db.policies.find_one(
        {"effective_from": {"$lte": merchant_day()}}, sort=[("effective_from", -1)], projection={"_id": 0},
    )


# What a stored case keeps of the customer and charge. The judge database user can read `cases`,
# so private fields (billing contact, verified requesters, card fingerprint, requester email)
# never go in; the admin read path re-attaches the billing contact from `customers`.
_STORED_CUSTOMER = ("_id", "name", "tier")
_STORED_CHARGE = ("_id", "order_id", "customer_id", "amount_cents", "refunded_cents", "disputed", "paid_at")


def storable_facts(facts: dict) -> dict:
    out = dict(facts)
    if out.get("customer"):
        out["customer"] = {k: out["customer"][k] for k in _STORED_CUSTOMER if k in out["customer"]}
    if out.get("charge"):
        out["charge"] = {k: out["charge"][k] for k in _STORED_CHARGE if k in out["charge"]}
    return out


def _held(policy: dict | None, reason: str, clause: str | None, amount: int, next_action: str) -> Decision:
    version = (policy or {}).get("version", "unavailable")
    return Decision(outcome="held", reason=reason, clause_id=clause, policy_version=version,
                    amount_cents=amount, entitlement_id=None, next_action=next_action)


def suggest_for_vague_order(db, claim: Claim) -> Claim:
    """Ask Cognee which order a vague email request means. Suggestion only: rules check 4
    still confirms it against the records. Only offers the sender's own verified account's orders."""
    if claim.channel != "email" or claim.suggested_order_id or not claim.sender_email:
        return claim
    if re.search(r"\d", claim.order_ref or "") or not claim.order_ref:
        return claim
    cust = db.customers.find_one({"verified_requesters": claim.sender_email.lower()})
    if not cust:
        return claim
    charges = list(db.charges.find({"customer_id": cust["_id"]},
                                  {"order_id": 1, "paid_at": 1, "requester_email": 1}))
    order_ids = [c["order_id"] for c in charges if c.get("order_id")]
    paid_orders = [(c["order_id"], str(c["paid_at"])) for c in charges
                   if c.get("order_id") and c.get("paid_at")
                   and (c.get("requester_email") or "").lower() == claim.sender_email.lower()]
    cases = db.cases.find({"facts.customer._id": cust["_id"], "facts.verified_requester": True},
                          {"claim.sender_email": 1})
    case_senders = {c["_id"]: (c.get("claim", {}).get("sender_email") or "").lower() for c in cases}
    events = db.events.find({"case_id": {"$in": list(case_senders)}, "type": {"$in": ["review_note", "feedback"]},
                             "payload.sent_to_cognee": True}, {"case_id": 1, "type": 1, "payload": 1})
    sources = memory.supported_sources(events, cust.get("name", ""), claim.sender_email.lower(),
                                      claim.order_ref, paid_orders, case_senders)
    order_id, source = asyncio.run(memory.suggest_order(
        claim.sender_email, claim.order_ref, order_ids, customer_id=cust["_id"],
        paid_orders=paid_orders, sources=sources))
    if order_id:
        return claim.model_copy(update={"suggested_order_id": order_id, "suggestion_source": source})
    return claim


def _reserve_and_execute(client, db, case_id, claim, facts, decision, policy, stripe_client, overrides,
                         save_case):
    """Check 9 and the Stripe call. Returns the final decision and records a racing winner in the facts."""
    amount = decision.amount_cents
    charge = facts["charge"]
    day = merchant_day()
    ensure_budget_day(db, day, policy["limits"]["per_day_cents"])

    def reserve(candidate):
        return ledger.reserve(client, db, case_id, candidate.entitlement_id, charge["_id"], amount, day,
                              save_case=lambda session: save_case(session, facts, candidate))

    result = reserve(decision)
    if result == "replayed" and decision.reason == "eligible_intro_guarantee":
        # A different charge can win the shared card key after our fact lookup.
        # Apply the ordinary policy to this charge, with a separate :full key.
        winner = db.entitlements.find_one({"_id": decision.entitlement_id})
        if winner and winner["charge_id"] != charge["_id"]:
            facts["intro_entitlement"] = winner
            decision = decide(claim, facts, policy, overrides)
            if decision.outcome != "refunded":
                return decision
            result = reserve(decision)
    if result == "reserved":
        ent = db.entitlements.find_one({"_id": decision.entitlement_id})
        execute(db, ent, stripe_client)
        return decision
    if result == "replayed":
        ent = db.entitlements.find_one({"charge_id": charge["_id"]}) or {}
        facts["existing_entitlement"] = ent
        return decision.model_copy(update={
            "outcome": "replayed", "reason": "replayed", "clause_id": None,
            "entitlement_id": ent.get("_id", decision.entitlement_id), "next_action": None})
    if result in ("disputed", "charge_unverified"):
        return _held(policy, result, None, amount, "Check the charge in Stripe")
    if result == "daily_budget":
        return _held(policy, "daily_budget", "C4", amount,
                     "Review, or wait for tomorrow's budget")
    return _held(policy, "balance_below_full", "C5", amount, "Review; no automatic partial refunds")


def _run(client, db, case_id, claim, policy, stripe_client, persist, overrides=frozenset()):
    facts = load_facts(db, claim)
    if policy is None:
        charge = facts.get("charge") or {}
        decision = _held(None, "policy_unavailable", None, charge.get("amount_cents", 0),
                         "Verify the effective merchant policy")
    else:
        decision = decide(claim, facts, policy, overrides)
    rules_decision = decision

    def save_case(session, facts, final):
        persist(session, facts, final)
        ledger.event(db, case_id, rules_decision.entitlement_id, "decided",
                     {"outcome": rules_decision.outcome, "reason": rules_decision.reason, "stage": "rules"}, session)
        if final != rules_decision:
            ledger.event(db, case_id, final.entitlement_id, "decided",
                         {"outcome": final.outcome, "reason": final.reason, "stage": "ledger"}, session)

    if decision.outcome == "refunded":
        decision = _reserve_and_execute(client, db, case_id, claim, facts, decision, policy, stripe_client,
                                        overrides, save_case)
    if decision.outcome != "refunded":
        day = merchant_day()
        budget = db.budget_days.find_one({"_id": day})
        if budget is None and policy is not None:
            budget = {"_id": day, "reserved_cents": 0, "cap_cents": policy["limits"]["per_day_cents"]}
        facts["decision_budget"] = budget
        with client.start_session() as session:
            session.with_transaction(lambda s: save_case(s, facts, decision))
    return facts, decision


def _fail_closed(db, case_id, policy, error: Exception):
    """An unexpected error mid-pipeline. If the reservation had already committed, the refund is
    still owed and the reconciler (or POST /cases/{id}/reconcile) completes it with the same
    idempotency key, so say so; otherwise hold. Never calls Stripe from here."""
    ent = db.entitlements.find_one({"case_id": case_id})
    ledger.event(db, case_id, ent["_id"] if ent else None, "system_error",
                 {"error": type(error).__name__})
    if ent:
        # The original clause, amount and verified facts committed with the entitlement.
        db.cases.update_one({"_id": case_id}, {"$addToSet": {"decision.notes": "recovered_after_error"}})
        return
    d = _held(policy, "system_error", None, 0, "Retry the request; nothing was reserved or refunded")
    db.cases.update_one({"_id": case_id, "decision": None},
                        {"$set": {"decision": d.model_dump(), "facts": {}}})


def process_claim(client, db, claim: Claim, proposal: dict | None = None, stripe_client=None,
                  started: float | None = None) -> dict:
    """Run one claim end to end and return the stored case. `started` is a perf_counter() reading
    taken before intake, so decision_ms covers the whole request, not just the rules."""
    t0 = started if started is not None else time.perf_counter()
    policy = load_policy(db)
    claim = suggest_for_vague_order(db, claim)
    case_id = uuid.uuid4().hex
    db.cases.insert_one({"_id": case_id, "request_id": claim.request_id, "thread_id": claim.thread_id,
                         "claim": claim.model_dump(), "proposal": proposal or {"remedy": claim.remedy},
                         "created_at": _now()})
    ledger.event(db, case_id, None, "proposed", {"remedy": claim.remedy, "quote": claim.quote,
                                                  "channel": claim.channel})

    def persist(session, facts, decision):
        db.cases.update_one({"_id": case_id}, {"$set": {
            "facts": storable_facts(facts), "decision": decision.model_dump(),
            "decision_ms": round((time.perf_counter() - t0) * 1000)}}, session=session)

    try:
        _run(client, db, case_id, claim, policy, stripe_client, persist)
    except Exception as e:  # fail closed: a hold, never a guess
        _fail_closed(db, case_id, policy, e)
    db.cases.update_one({"_id": case_id}, {"$set": {"decision_ms": round((time.perf_counter() - t0) * 1000)}})
    return db.cases.find_one({"_id": case_id})


def review_case(client, db, case_id: str, action: str, reviewer: str, reason: str,
                order_id: str | None = None, stripe_client=None) -> dict:
    """Record a human review. Approval re-runs the rules with only the waiver the hold allows,
    so a reviewer can never redirect a refund, exceed the balance, pay twice or bust the daily cap."""
    case = db.cases.find_one({"_id": case_id})
    if not case:
        raise KeyError(case_id)
    if action not in ("approve", "deny"):
        raise ReviewError("action must be approve or deny")
    decision = case.get("decision") or {}
    if (case.get("review") or {}).get("action") == "deny":
        raise ReviewError("the reviewer already denied this case")
    if decision.get("outcome") not in ("held", "credit_offer_pending"):
        raise ReviewError("the case is not awaiting review")
    if not reviewer.strip() or not reason.strip():
        raise ReviewError("reviewer and reason are required")

    review = {"action": action, "reviewer": reviewer, "reason": reason, "at": _now()}
    selector = {"_id": case_id, "review_revision": case.get("review_revision"),
                "decision.outcome": decision["outcome"], "review.action": {"$ne": "deny"}}

    def save_review(session, fields):
        result = db.cases.update_one(selector, {"$set": {"review": review, **fields},
                                                "$inc": {"review_revision": 1}}, session=session)
        if not result.matched_count:
            raise ReviewError("another reviewer already changed this case")
        ledger.event(db, case_id, decision.get("entitlement_id"), "reviewed",
                     {"action": action, "reviewer": reviewer, "reason": reason, "order_id": order_id}, session)

    if action == "deny":
        with client.start_session() as session:
            session.with_transaction(lambda s: save_review(s, {}))
        return db.cases.find_one({"_id": case_id})

    if decision.get("outcome") != "held" or decision.get("reason") not in APPROVABLE:
        raise ReviewError(f"a {decision.get('outcome')}/{decision.get('reason')} case cannot be approved for cash")
    overrides = set(APPROVABLE[decision["reason"]])
    claim = Claim(**case["claim"])
    # The reviewer resolves the hold, not the remedy: a "credit" request stays a credit request and
    # can never become cash here. Only an unclear remedy is read as the refund being approved.
    update = {"remedy": "refund"} if claim.remedy == "unclear" else {}
    if "order" in overrides:
        if not order_id or not order_id.strip():
            raise ReviewError("order_id is required to resolve this hold")
        update.update(order_ref=order_id, suggested_order_id=None)
    claim = claim.model_copy(update=update)

    policy = load_policy(db)

    def persist(session, facts, new):
        save_review(session, {"claim": claim.model_dump(), "facts": storable_facts(facts),
                              "decision": new.model_dump()})

    facts, new = _run(client, db, case_id, claim, policy, stripe_client, persist, frozenset(overrides))
    if ("order" in overrides and order_id and claim.sender_email
            and facts.get("verified_requester") and (facts.get("charge") or {}).get("order_id") == order_id):
        note = (f"Reviewer note on case {case_id}: when {claim.sender_email} says "
                f"'{case['claim'].get('order_ref')}', they mean order {order_id}.")
        sent = asyncio.run(memory.remember_note(note, customer_id=facts["customer"]["_id"]))
        ledger.event(db, case_id, new.entitlement_id, "review_note", {
            "sent_to_cognee": sent, "order_id": order_id, "order_ref": case["claim"].get("order_ref")})
    return db.cases.find_one({"_id": case_id})


def reconcile_case(db, case_id: str, stripe_client=None) -> dict:
    """Manual retry with the same idempotency key (the reconciler's fallback)."""
    ent = db.entitlements.find_one({"case_id": case_id})
    if not ent:
        raise ReviewError("case has no entitlement to reconcile")
    if ent["status"] not in ("authorized", "unknown", "pending"):
        raise ReviewError(f"entitlement is {ent['status']}; nothing to reconcile")
    attempt(db, ent, stripe_client)
    return db.cases.find_one({"_id": case_id})


def record_feedback(db, case_id: str, reviewer: str, text: str) -> dict:
    """Feedback goes to the event log and to Cognee. It changes no rule or setting."""
    case = db.cases.find_one({"_id": case_id})
    if not case:
        raise KeyError(case_id)
    facts = case.get("facts") or {}
    customer = facts.get("customer") or {}
    sent = bool(facts.get("verified_requester")) and asyncio.run(memory.remember_note(
        f"Reviewer feedback on case {case_id}: {text}", customer_id=customer.get("_id", "")))
    ledger.event(db, case_id, (case.get("decision") or {}).get("entitlement_id"), "feedback",
                 {"reviewer": reviewer, "text": text, "sent_to_cognee": sent})
    return case


def results(db) -> dict:
    """Observed numbers for the submission: cases by outcome and reason, the Stripe statuses
    actually stored, and measured time to decision. Reads only; invents nothing."""
    cases = list(db.cases.find({}, {"decision": 1, "decision_ms": 1, "claim.channel": 1}))
    by_outcome, by_reason, by_channel = {}, {}, {}
    for c in cases:
        d = c.get("decision") or {}
        outcome = d.get("outcome", "undecided")
        by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
        key = f'{outcome}/{d.get("reason", "-")}'
        by_reason[key] = by_reason.get(key, 0) + 1
        ch = (c.get("claim") or {}).get("channel", "email")
        by_channel[ch] = by_channel.get(ch, 0) + 1
    statuses = {r["_id"]: r["n"] for r in db.entitlements.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}])}
    ms = sorted(c["decision_ms"] for c in cases if isinstance(c.get("decision_ms"), int))
    timing = None
    if ms:
        p95_rank = (95 * len(ms) + 99) // 100  # nearest rank, one-based
        timing = {"n": len(ms), "median_ms": median(ms), "p95_ms": ms[p95_rank - 1], "max_ms": ms[-1],
                  "mean_ms": round(sum(ms) / len(ms)), "under_10s": sum(1 for m in ms if m < 10_000)}
    return {"cases": len(cases), "by_outcome": by_outcome, "by_outcome_reason": by_reason,
            "by_channel": by_channel, "entitlement_status": statuses,
            "refund_ids_recorded": db.entitlements.count_documents({"stripe_refund_id": {"$exists": True, "$ne": None}}),
            "decision_time": timing}
