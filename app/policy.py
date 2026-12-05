"""Policy v1 fallback. Owner: Jason.

The source of truth is data/seed/policy_v1.json (loaded into the `policies` collection by
data/seed/load.py with _id = version). rules.decide() takes a policy dict of that shape:
`limits` (per_refund_cents, per_day_cents, cash_refund_max_day, gold_credit_offer_min_day,
gold_credit_offer_max_day) and `clauses` (C1 cash window, C2 Gold credit offer, C3 original
payment method, C4 agent limits ($200 per refund, $1,000 per merchant day), C5 no automatic partial refunds).
"""
import json
from pathlib import Path

DEFAULT_POLICY: dict = json.loads(
    (Path(__file__).resolve().parents[1] / "data" / "seed" / "policy_v1.json").read_text()
)
