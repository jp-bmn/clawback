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


def supported_sources(events, customer_name, sender, phrase, paid_orders, case_senders):
    """Map each applicable, indexed note to the one order supported by merchant records.

    A review can explicitly resolve an order for that requester. Free-text feedback
    can state the account's latest-paid-order convention. Other prose stays advisory.
    """
    paid = dict(paid_orders)
    if not paid:
        return {}
    latest_date = max(date[:10] for date in paid.values())
    latest = [oid for oid, date in paid.items() if date[:10] == latest_date]
    convention = re.compile(
        rf"""(?:At {re.escape(customer_name)},\s*)?['"]{re.escape(phrase)}['"] means """
        r"the (?:most recent|latest) paid order placed by the requester\.?", re.I)
    direct_feedback = re.compile(
        rf"""{re.escape(sender)} means order ([\w-]+) by ['"]{re.escape(phrase)}['"]\.?""", re.I)
    pairs = {}
    for event in events:
        case_id, payload = event["case_id"], event["payload"]
        if not payload.get("sent_to_cognee"):
            continue
        if event["type"] == "review_note":
            if (case_senders.get(case_id) != sender
                    or (payload.get("order_ref") or "").casefold() != phrase.casefold()):
                continue
            order = payload.get("order_id")
        elif event["type"] == "feedback":
            text = (payload.get("text") or "").strip()
            direct = direct_feedback.fullmatch(text)
            if direct and case_senders.get(case_id) == sender:
                order = direct.group(1)
            elif convention.fullmatch(text):
                if len(latest) != 1:
                    return {}
                order = latest[0]
            else:
                continue
        else:
            continue
        if order in paid:
            if pairs and order not in pairs.values():
                return {}  # two applicable notes disagree about the order
            pairs[case_id] = order
    return pairs


def parse_suggestion(results, orders, sources):
    """An answer needs one candidate and a source recorded for this customer's cases."""
    if isinstance(results, str):
        results = [results]
    if not isinstance(results, (list, tuple)) or len(results) != 1:
        return None, None
    item = results[0]
    # Cognee graph results carry the generated answer in text. Metadata and the
    # original prompt can contain IDs too; neither is a generated answer.
    if isinstance(item, dict):
        answer = item.get("text") if item.get("source") == "graph" else None
    else:
        answer = item if isinstance(item, str) else getattr(item, "text", None)
        if not isinstance(item, str) and getattr(item, "source", None) != "graph":
            return None, None
    if not isinstance(answer, str):
        return None, None
    match = re.fullmatch(
        r"ORDER\s*[:=]\s*([\w-]+)[\s,;|]+CASE\s*[:=]\s*([\w-]+)",
        answer.strip(), flags=re.I)
    if not match:
        return None, None
    order, case = match.groups()
    if order not in orders or sources.get(case) != order:
        return None, None
    return order, f"Reviewer note on case {case}"


async def suggest_order(sender_email, order_ref, customer_order_ids, *, customer_id, paid_orders, sources):
    if not ENABLED or not sources or not paid_orders:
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
    candidates = [order for order, _ in paid_orders if order in customer_order_ids]
    return parse_suggestion(results, candidates, sources)
