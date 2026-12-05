"""Verify the seeded vague-order lookup against Cognee in a fresh dataset.

For a Google-only configuration, run in the shell that starts the private API:

    export COGNEE_ENABLED=1 LLM_PROVIDER=gemini LLM_MODEL=gemini/gemini-3.5-flash-lite
    export EMBEDDING_PROVIDER=gemini EMBEDDING_MODEL=gemini/gemini-embedding-001
    export EMBEDDING_DIMENSIONS=768
    export LLM_API_KEY="$GEMINI_API_KEY" EMBEDDING_API_KEY="$GEMINI_API_KEY"
    python -m scripts.check_cognee

The probe uses synthetic data, a unique account dataset, and no Atlas or Stripe calls.
It intentionally leaves the dataset available for review in Cognee's own storage.
Earlier unscoped notes must be recorded again for the account before they can be cited.
"""
import asyncio
import json
import uuid
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
from app import memory

SEED = Path(__file__).resolve().parents[1] / "data" / "seed"


async def main():
    customer_id = f"probe_{uuid.uuid4().hex}"
    sender = "marcus.webb@tidewaterbooks.example"
    orders = [c for c in json.loads((SEED / "charges.json").read_text())
              if c.get("requester_email") == sender]
    case_id = uuid.uuid4().hex
    note = json.loads((SEED / "expected.json").read_text())["vague_1"]["reviewer_note"]
    args = (sender, "my last order", [c["order_id"] for c in orders])
    context = dict(customer_id=customer_id,
                   paid_orders=[(c["order_id"], c["paid_at"]) for c in orders])
    if await memory.suggest_order(*args, **context, sources={}) != (None, None):
        raise SystemExit("FAIL: a request without a reviewer source must stay ambiguous")
    if not await memory.remember_note(f"Reviewer feedback on case {case_id}: {note}",
                                      customer_id=customer_id):
        raise SystemExit("FAIL: Cognee did not store the synthetic reviewer note")
    events = [{"type": "feedback", "case_id": case_id, "payload": {"text": note, "sent_to_cognee": True}}]
    sources = memory.supported_sources(events, "Tidewater Books", sender, "my last order",
                                      context["paid_orders"], {})
    result = await memory.suggest_order(*args, **context, sources=sources)
    if result != ("ORD-3004", f"Reviewer note on case {case_id}"):
        raise SystemExit("FAIL: recall did not identify the expected order and source")
    print("PASS: ambiguous before the note; ORD-3004 with the verified reviewer case after it")


if __name__ == "__main__":
    asyncio.run(main())
