"""Reconcile: separate worker process. Change stream on entitlements with status unknown;
retries with the same idempotency key. Owner: Jason.

See docs/PRD.md, "Refund once" (reconcile()). Run with: python -m app.reconcile
"""


def reconcile(db):
    raise NotImplementedError("Jason: see docs/PRD.md, Refund once")


if __name__ == "__main__":
    raise SystemExit("reconcile worker not implemented yet")
