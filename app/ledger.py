"""Ledger: one Atlas transaction reserves budget + entitlement + reserved event. Owner: Jason.

See docs/PRD.md, "Refund once" (reserve()).
"""
from datetime import datetime, timezone

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.db import ensure_budget_day
from app.models import recorded_cents


class _Abort(Exception):
    """Raised inside the transaction callback so with_transaction aborts and rolls back."""

    def __init__(self, result: str):
        self.result = result


def event(db, case_id, ent_id, type_, payload, session=None, *, processor_revision=None):
    """Append an event. Events are insert-only: nothing in the app updates or deletes them."""
    db.events.insert_one(
        {"case_id": case_id, "entitlement_id": ent_id, "type": type_, "payload": payload,
         "at": datetime.now(timezone.utc),
         **({"processor_revision": processor_revision} if processor_revision is not None else {})},
        session=session,
    )


def reserve(client, db, case_id, ent_id, charge_id, amount_cents, day, *, save_case=None) -> str:
    """Reserve entitlement + daily budget + charge balance atomically.

    Returns "reserved", "replayed" (entitlement id or charge already holds an entitlement),
    "daily_budget", "disputed", "charge_unverified" or "balance_below_full".
    A rejected transaction leaves the entitlement, budget and balance unchanged.

    The entitlement is inserted first so a repeat on the same charge reports "replayed"
    (the charge's refunded_cents is already full then and would otherwise read as
    "balance_below_full").
    """
    if isinstance(amount_cents, bool) or not isinstance(amount_cents, int) or amount_cents <= 0:
        raise ValueError(f"amount_cents must be a positive int, got {amount_cents!r}")
    ensure_budget_day(db, day)

    def txn(session):
        db.entitlements.insert_one(
            {"_id": ent_id, "charge_id": charge_id, "case_id": case_id,
             "amount_cents": amount_cents, "day": day, "status": "authorized",
             "reserved_at": datetime.now(timezone.utc)},
            session=session,
        )
        got = db.budget_days.find_one_and_update(
            {"_id": day, "$expr": {"$lte": [{"$add": ["$reserved_cents", amount_cents]}, "$cap_cents"]}},
            {"$inc": {"reserved_cents": amount_cents}},
            return_document=ReturnDocument.AFTER, session=session,
        )
        if got is None:
            raise _Abort("daily_budget")
        # Recheck the authorized full charge against its current state inside the transaction.
        result = db.charges.update_one(
            {"_id": charge_id, "disputed": False,
             "amount_cents": {"$eq": amount_cents, "$type": ["int", "long"]},
             "refunded_cents": {"$eq": 0, "$type": ["int", "long"]}},
            {"$inc": {"refunded_cents": amount_cents}}, session=session,
        )
        if result.matched_count == 0:
            charge = db.charges.find_one({"_id": charge_id}, session=session)
            if charge and charge.get("disputed") is True:
                raise _Abort("disputed")
            if charge and (
                charge.get("disputed") is not False
                or recorded_cents(charge.get("amount_cents")) != amount_cents
                or recorded_cents(charge.get("refunded_cents")) is None
            ):
                raise _Abort("charge_unverified")
            raise _Abort("balance_below_full")
        if save_case is not None:
            save_case(session)
        event(db, case_id, ent_id, "reserved", {"amount_cents": amount_cents, "day": day, "budget": got}, session)

    try:
        with client.start_session() as session:
            session.with_transaction(txn)  # retries transient write conflicts
    except _Abort as a:
        return a.result
    except DuplicateKeyError:  # _id or charge_id unique index; transaction was aborted
        return "replayed"
    return "reserved"
