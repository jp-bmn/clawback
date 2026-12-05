"""Cognee stores reviewer notes and proposes orders. Merchant checks decide every refund."""
import asyncio
import os
import re

ENABLED = os.getenv("COGNEE_ENABLED", "1") == "1"
TIMEOUT_S = float(os.getenv("COGNEE_TIMEOUT_S", "8"))
WRITE_TIMEOUT_S = float(os.getenv("COGNEE_WRITE_TIMEOUT_S", "60"))


async def remember_note(text: str, *, customer_id: str) -> bool:
    if not ENABLED or not customer_id:
        return False
    try:
        import cognee

        await asyncio.wait_for(
            cognee.remember(text, dataset_name=f"clawback_{customer_id}"), WRITE_TIMEOUT_S)
        return True
    except Exception:
        return False


def parse_suggestion(results, orders, sources):
    """An answer needs one candidate and a source recorded for this customer's cases."""
    pairs = set(re.findall(
        r"ORDER\s*[:=]\s*([\w-]+)[\s,;|]+CASE\s*[:=]\s*([\w-]+)",
        str(results), flags=re.I))
    if len(pairs) != 1:
        return None, None
    order, case = pairs.pop()
    if order not in orders or case not in sources:
        return None, None
    return order, f"Reviewer note on case {case}"


async def suggest_order(sender_email, order_ref, customer_order_ids, *, customer_id, paid_orders, sources):
    if not ENABLED or not sources or not customer_order_ids:
        return None, None
    try:
        import cognee

        query = (
            f"Using the recorded reviewer notes, interpret {order_ref!r} for {sender_email}. "
            f"The requester's paid order IDs and dates are {paid_orders!r}. "
            "Apply the reviewer's interpretation to THIS requester's orders. "
            "When it identifies one order, reply exactly ORDER: <order ID> CASE: <source case ID> "
            "using the case ID in the original reviewer note. Otherwise reply UNKNOWN.")
        results = await asyncio.wait_for(
            cognee.recall(query, datasets=[f"clawback_{customer_id}"]), TIMEOUT_S)
    except Exception:
        return None, None
    candidates = [order for order, _ in paid_orders] if paid_orders else customer_order_ids
    return parse_suggestion(results, candidates, sources)
