"""Rules: checks 1-8 of the authorization order. Owner: Jason.

Pure functions, no I/O. See docs/PRD.md, "Authorization". Check 2 (redirect) runs before
identity. Check 9 is the ledger transaction, not here. The first failing check decides.
Model confidence and risk scores are never inputs.
"""
import re

from app.models import Claim, Decision, recorded_cents

# Domain look-alike thresholds (not in the policy file).
DOMAIN_MAX_EDIT_DISTANCE = 2
DOMAIN_MAX_AGE_DAYS = 30


def decide(
    claim: Claim, facts: dict, policy: dict, overrides: frozenset[str] = frozenset()
) -> Decision:
    lim = policy.get("limits") or {}
    charge = facts.get("charge")
    customer = facts.get("customer")
    charge_amount = recorded_cents((charge or {}).get("amount_cents")) or 0
    notes: list[str] = []

    def out(outcome, reason, clause_id=None, amount=None, entitlement_id=None, next_action=None):
        return Decision(
            outcome=outcome,
            reason=reason,
            clause_id=clause_id,
            policy_version=policy["version"],
            amount_cents=charge_amount if amount is None else amount,
            entitlement_id=entitlement_id,
            next_action=next_action,
            notes=notes,
        )

    def held(reason, clause_id, next_action):
        return out("held", reason, clause_id, next_action=next_action)

    # 1. Which order, and what remedy? An order is named by a digit in order_ref or a suggestion.
    named = bool(claim.suggested_order_id) or bool(re.search(r"\d", claim.order_ref or ""))
    if facts.get("order_resolution") == "ambiguous" or (
        "order" not in overrides and (claim.remedy == "unclear" or not named)
    ):
        return held("ambiguous_request", None, "A reviewer picks the order; the note goes to Cognee")

    clauses = {c.get("id") for c in policy.get("clauses") or []
               if isinstance(c, dict) and isinstance(c.get("text"), str) and c["text"].strip()}
    # The v1 rulebook has no authority without the governing terms and numeric limits.
    required = {"C1", "C3", "C4", "C5"}
    if claim.remedy == "intro_guarantee":
        required.add("C6")
    if not required.issubset(clauses) or not isinstance(lim, dict) or any(
        recorded_cents(lim.get(k)) is None for k in
        ("cash_refund_max_day", "per_refund_cents", "per_day_cents",
         "gold_credit_offer_min_day", "gold_credit_offer_max_day")
    ):
        return held("policy_unavailable", None, "Verify the effective merchant policy")

    # 2. Refunds go only to the original method (before identity, even for unverified senders).
    if claim.new_destination_requested and "destination" not in overrides:
        return held(
            "redirect_blocked",
            "C3",
            "Verify with the billing contact on file; the refund can go only to the original payment method",
        )

    # 3. Identity.
    if not facts.get("verified_requester") and "identity" not in overrides:
        ev = facts.get("domain_evidence") or {}
        dist, age = ev.get("edit_distance"), ev.get("registered_days_ago")
        lookalike = (
            ev.get("lookup_ok") is True
            and age is not None
            and age <= DOMAIN_MAX_AGE_DAYS
            and dist is not None
            and 1 <= dist <= DOMAIN_MAX_EDIT_DISTANCE
        )
        return held(
            "suspected_impersonation" if lookalike else "unverified_requester",
            None,
            "Verify with the billing contact on file",
        )

    # 4. The charge must exist, be paid, belong to the customer, and not be disputed.
    days = facts.get("days_since_payment")
    if (
        not charge
        or days is None
        or days < 0
        or not customer
        or charge.get("customer_id") != customer.get("_id")
    ):
        return held("charge_unverified", None, "Check the charge in Stripe")
    if charge.get("disputed") is True:
        return held("disputed", None, "Check the charge in Stripe")

    if charge.get("disputed") is not False:
        return held("charge_unverified", None, "Check the charge in Stripe")

    # 5. One refund per charge; intro guarantee once per card.
    existing = facts.get("existing_entitlement")
    if existing:
        return out(
            "replayed",
            "replayed",
            None,
            amount=existing.get("amount_cents", charge_amount),
            entitlement_id=existing["_id"],
        )
    entitlement_id = f"{charge['_id']}:full"
    intro = False
    if claim.remedy == "intro_guarantee":
        if facts.get("intro_entitlement"):
            notes.append("promo_already_used: C6 limits the intro guarantee to once per payment card")
        elif customer.get("card_fingerprint"):
            intro = True
            entitlement_id = f"{customer['card_fingerprint']}:intro_guarantee"
        else:
            notes.append("no_card_fingerprint")

    # 6. Window. Gemini's remedy never converts credit / no-cash to cash.
    credit_next = "Reviewer decides on the credit offer"
    cash_window = days <= lim["cash_refund_max_day"]
    gold_window = (not cash_window and customer.get("tier") == "gold"
                   and lim["gold_credit_offer_min_day"] <= days <= lim["gold_credit_offer_max_day"])
    if (cash_window and claim.remedy == "credit") or gold_window:
        if "C2" not in clauses:
            return held("policy_unavailable", None, "Verify the store-credit terms")
        reason = "gold_credit_window" if gold_window else "credit_requested"
        return out("credit_offer_pending", reason, "C2", next_action=credit_next)
    if not cash_window:
        return out("no_cash_entitlement", "outside_cash_window", "C1")

    # 7. Always the full charge amount, never a partial.
    refunded = recorded_cents(charge.get("refunded_cents"))
    if charge_amount <= 0 or refunded is None or refunded > charge_amount:
        return held("charge_unverified", None, "Check the charge in Stripe")
    remaining = charge_amount - refunded
    if remaining < charge_amount or (
        claim.amount_cents is not None and claim.amount_cents != charge_amount
    ):
        reason = "balance_below_full" if remaining < charge_amount else "partial_not_automatic"
        return held(reason, "C5", "Review; no automatic partial refunds")

    # 8. Per-refund limit.
    if charge_amount > lim["per_refund_cents"] and "limit" not in overrides:
        return held("over_per_refund_limit", "C4", "Review")

    return out(
        "refunded",
        "eligible_intro_guarantee" if intro else "eligible",
        "C6" if intro else "C1",
        entitlement_id=entitlement_id,
    )
