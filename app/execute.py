"""Execute: Stripe test refund with idempotency key, status mapping, budget release on
failed, result events. Owner: Jason.

See docs/PRD.md, "Refund once" (execute()).

Never creates a second refund: every attempt for an entitlement uses the entitlement id as
the Stripe idempotency key, and an entitlement that already knows its refund id is looked up
instead. Stripe trouble never raises; it leaves the entitlement `unknown` with the
reservation kept, for the reconciler to retry.
"""
import os

from pymongo import ReturnDocument

from app.ledger import event

try:  # stripe-python >= 8
    from stripe import APIConnectionError
except ImportError:  # older stripe-python
    from stripe.error import APIConnectionError  # noqa: F401  (re-exported for callers/tests)

KNOWN = ("pending", "succeeded", "failed")
ACTIVE = ("authorized", "pending", "unknown")  # statuses execute() may still act on


class _MissingKey(Exception):
    pass


class _NotTestKey(Exception):
    pass


TEST_KEY_PREFIXES = ("sk_test_", "rk_test_")


def _default_stripe():
    import stripe

    key = os.environ.get("STRIPE_SECRET_KEY")
    if not key:
        raise _MissingKey("STRIPE_SECRET_KEY is not set")
    if not key.startswith(TEST_KEY_PREFIXES):  # test mode only: never send a live key anywhere
        raise _NotTestKey("STRIPE_SECRET_KEY is not a test-mode key")
    stripe.api_key = key
    return stripe


def _call_stripe(client, ent):
    client = client or _default_stripe()
    if ent.get("stripe_refund_id"):
        return client.Refund.retrieve(ent["stripe_refund_id"])
    return client.Refund.create(
        charge=ent["charge_id"], amount=ent["amount_cents"], idempotency_key=ent["_id"]
    )


def _field(obj, name):
    try:
        return obj[name]
    except (KeyError, TypeError, IndexError):
        return getattr(obj, name, None)


def _fields(status, refund_id):
    return {"status": status, **({"stripe_refund_id": refund_id} if refund_id else {})}


def _release(db, ent, session):
    amount = ent["amount_cents"]
    budget = db.budget_days.find_one_and_update(
        {"_id": ent["day"]}, {"$inc": {"reserved_cents": -amount}},
        return_document=ReturnDocument.AFTER, session=session,
    )
    db.charges.update_one({"_id": ent["charge_id"]}, {"$inc": {"refunded_cents": -amount}}, session=session)
    event(db, ent["case_id"], ent["_id"], "budget_released",
          {"amount_cents": amount, "day": ent["day"], "budget": budget}, session)


def execute(db, ent, stripe_client=None) -> dict:
    """Submit or retrieve once, then transact the observation with the accepted state."""
    started = db.entitlements.find_one({"_id": ent["_id"]})
    if started is None or started["status"] not in ACTIVE:
        return started if started is not None else ent

    try:
        refund = _call_stripe(stripe_client, started)
        raw, refund_id = _field(refund, "status"), _field(refund, "id")
    except Exception as e:
        status, refund_id = "unknown", None
        event_type, payload = "stripe_unreachable", {"error": type(e).__name__}
    else:
        status = raw if raw in KNOWN else "unknown"
        event_type = "stripe_result"
        payload = {"status": status, "raw_status": raw, "refund_id": refund_id}

    def record(session):
        current = db.entitlements.find_one({"_id": ent["_id"]}, session=session)
        revision = current.get("processor_revision", 0)
        stale = revision != started.get("processor_revision", 0)
        # A terminal observation supersedes concurrent nonterminal replies. Once a
        # terminal state commits, later observations are recorded only for the audit.
        accepted = current["status"] in ACTIVE and (not stale or status in ("failed", "succeeded"))
        fields = _fields(status, refund_id or current.get("stripe_refund_id"))
        changed = accepted and any(current.get(key) != value for key, value in fields.items())
        if changed:
            revision += 1
            db.entitlements.update_one({"_id": ent["_id"]},
                                       {"$set": {**fields, "processor_revision": revision}}, session=session)
        event(db, current["case_id"], current["_id"], event_type,
              payload if accepted else {**payload, "accepted": False}, session, processor_revision=revision)
        if changed and status == "failed":
            _release(db, current, session)

    with db.client.start_session() as session:
        session.with_transaction(record)
    return db.entitlements.find_one({"_id": ent["_id"]})
