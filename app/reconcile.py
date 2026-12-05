"""Reconcile: separate worker process. Change stream on entitlements with status unknown;
retries with the same idempotency key. Owner: Jason.

See docs/PRD.md, "Refund once" (reconcile()). Run with: python -m app.reconcile

It also recovers `authorized` entitlements (reserved, but the process died before Stripe was
called): at startup and then periodically, once the reservation is old enough.

A retry that is still `unknown` changes nothing on the entitlement, so the stream does not
fire again: one automatic attempt per transition to unknown; later retries are manual.
"""
import threading
import time
from datetime import datetime, timedelta, timezone

from app.execute import ACTIVE, execute
from app.ledger import event

PIPELINE = [{"$match": {
    "operationType": {"$in": ["update", "replace", "insert"]},
    "fullDocument.status": "unknown",
}}]


def attempt(db, ent, stripe_client=None) -> dict:
    """Log a reconcile_attempt, then retry the refund with the same idempotency key."""
    cur = db.entitlements.find_one({"_id": ent["_id"]})
    if cur is None or cur["status"] not in ACTIVE:
        return cur if cur is not None else ent
    event(db, cur["case_id"], cur["_id"], "reconcile_attempt", {"status": cur["status"]})
    return execute(db, cur, stripe_client)


def stranded(db, older_than_s: float = 0) -> list[dict]:
    """Entitlements still `authorized` whose reservation is at least `older_than_s` old.

    A crash between the ledger commit and the Stripe call leaves one of these: budget and
    charge balance are reserved but Stripe never heard of it. Retrying with the entitlement
    id as the idempotency key is safe even if the original call is still in flight.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than_s)
    ids = [e["entitlement_id"] for e in db.events.find({"type": "reserved", "at": {"$lte": cutoff.replace(tzinfo=None)}},
                                                       {"entitlement_id": 1})]
    return list(db.entitlements.find({"status": "authorized", "_id": {"$in": ids}})) if ids else []


def reconcile(db, stripe_client=None, stop: threading.Event | None = None,
              ready: threading.Event | None = None, max_await_ms: int = 250,
              stranded_every_s: float = 60, stranded_after_s: float = 60) -> int:
    """Watch entitlements and retry each `unknown` one until `stop` is set.

    The stream is opened before the startup sweep of existing `unknown` entitlements, so
    nothing between the two is missed. `authorized` entitlements (reserved, never sent) are
    retried at startup and then every `stranded_every_s` once they are `stranded_after_s`
    old. Returns the number of attempts made.
    """
    stop = stop or threading.Event()
    attempts = 0
    with db.entitlements.watch(PIPELINE, full_document="updateLookup",
                               max_await_time_ms=max_await_ms) as stream:
        for ent in [*db.entitlements.find({"status": "unknown"}), *stranded(db)]:
            attempt(db, ent, stripe_client)
            attempts += 1
        next_sweep = time.monotonic() + stranded_every_s
        if ready is not None:
            ready.set()
        while not stop.is_set():
            if time.monotonic() >= next_sweep:
                next_sweep = time.monotonic() + stranded_every_s
                for ent in stranded(db, stranded_after_s):
                    attempt(db, ent, stripe_client)
                    attempts += 1
            change = stream.try_next()
            if change is None:
                continue
            attempt(db, change["fullDocument"], stripe_client)
            attempts += 1
    return attempts


def main() -> None:
    from app.db import get_client, get_db

    while True:
        client = None
        try:
            client = get_client("app")
            print("reconcile: watching entitlements for status=unknown", flush=True)
            reconcile(get_db(client))
        except KeyboardInterrupt:
            return
        except Exception as e:  # reconnect on any error (network, failover, resume token)
            print(f"reconcile: {type(e).__name__}: {e}; reconnecting in 3s", flush=True)
            time.sleep(3)
        finally:
            if client is not None:
                client.close()


if __name__ == "__main__":
    main()
