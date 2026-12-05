"""Rules: checks 1-8 of the authorization order. Owner: Jason.

Pure functions, no I/O. See docs/PRD.md, "Authorization". Check 2 (redirect) runs before
identity. Check 9 is the ledger transaction, not here.
"""
from app.models import Claim, Decision


def decide(claim: Claim, facts: dict, policy: dict) -> Decision:
    raise NotImplementedError("Jason: see docs/PRD.md, Authorization")
