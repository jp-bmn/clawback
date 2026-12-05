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


def _fail_and_release(db, ent, refund_id):
    """One transaction: mark failed and give back the budget and the charge balance."""
    amount = ent["amount_cents"]

    def txn(session):
        res = db.entitlements.update_one(
            {"_id": ent["_id"], "status": {"$in": list(ACTIVE)}},
            {"$set": _fields("failed", refund_id)},
            session=session,
        )
        if res.modified_count == 0:  # someone else already moved it
            return
        budget = db.budget_days.find_one_and_update(
            {"_id": ent["day"]}, {"$inc": {"reserved_cents": -amount}},
            return_document=ReturnDocument.AFTER, session=session,
        )
        db.charges.update_one({"_id": ent["charge_id"]}, {"$inc": {"refunded_cents": -amount}}, session=session)
        event(db, ent["case_id"], ent["_id"], "budget_released", {"amount_cents": amount, "day": ent["day"], "budget": budget}, session)

    with db.client.start_session() as session:
        session.with_transaction(txn)


def execute(db, ent, stripe_client=None) -> dict:
    """Submit (or re-check) the refund for `ent`; returns the entitlement as stored."""
    cur = db.entitlements.find_one({"_id": ent["_id"]})
    if cur is None or cur["status"] not in ACTIVE:
        return cur if cur is not None else ent
    case_id, ent_id = cur["case_id"], cur["_id"]

    try:
        refund = _call_stripe(stripe_client, cur)
        raw, refund_id = _field(refund, "status"), _field(refund, "id")
    except Exception as e:  # lost reply, timeout, auth, rate limit, missing key...: unverified
        status, raw, refund_id = "unknown", None, None
        event(db, case_id, ent_id, "stripe_unreachable", {"error": type(e).__name__})
    else:
        status = raw if raw in KNOWN else "unknown"
        event(db, case_id, ent_id, "stripe_result",
              {"status": status, "raw_status": raw, "refund_id": refund_id})

    refund_id = refund_id or cur.get("stripe_refund_id")
    if status == cur["status"] and refund_id == cur.get("stripe_refund_id"):
        return cur  # nothing new: do not rewrite the document (would re-trigger the change stream)
    if status == "failed":
        _fail_and_release(db, cur, refund_id)
    else:
        db.entitlements.update_one(
            {"_id": ent_id, "status": {"$in": list(ACTIVE)}},
            {"$set": _fields(status, refund_id)},
        )
    return db.entitlements.find_one({"_id": ent_id})
