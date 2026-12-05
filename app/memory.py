"""Memory: Cognee remembers threads and reviewer notes and suggests which order a vague
request means. Owner: Joel.

Suggests only. rules.py check 4 confirms every suggestion against merchant records.
Hard cutoff 2:30 PM: if this isn't resolving the demo fixture, set COGNEE_ENABLED=0 and
vague requests stay held as ambiguous_request (docs/PRD.md, "Fallbacks").

Run scripts/check_cognee.py first to confirm the remember/recall round trip and which
LLM key Cognee needs.
"""
from __future__ import annotations

import asyncio
import os

ENABLED = os.getenv("COGNEE_ENABLED", "1") == "1"
TIMEOUT_S = float(os.getenv("COGNEE_TIMEOUT_S", "8"))


async def remember_note(text: str) -> bool:
    """Store a reviewer note or thread summary. Returns False on any failure."""
    if not ENABLED:
        return False
    try:
        import cognee

        await asyncio.wait_for(cognee.remember(text), TIMEOUT_S)
        return True
    except Exception:
        return False


async def suggest_order(
    sender_email: str, order_ref: str, customer_order_ids: list[str]
) -> tuple[str | None, str | None]:
    """Return (order_id, source) only when exactly one of this customer's orders appears
    in what Cognee recalls. Anything else returns (None, None), and the case stays held."""
    if not ENABLED or not customer_order_ids:
        return None, None
    try:
        import cognee

        query = f"Which order did {sender_email} mean by '{order_ref}'?"
        results = await asyncio.wait_for(cognee.recall(query), TIMEOUT_S)
    except Exception:
        return None, None
    items = results if isinstance(results, list) else [results]
    hits: dict[str, str] = {}
    for item in items:
        text = str(item)
        for oid in customer_order_ids:
            if oid in text:
                hits.setdefault(oid, text[:160])
    if len(hits) != 1:
        return None, None
    oid, snippet = next(iter(hits.items()))
    return oid, f"Cognee recall: {snippet}"
