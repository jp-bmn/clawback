"""Setup check: one Gemini extraction returns a valid Claim.

Run from the repo root:  python -m scripts.check_gemini
Needs GEMINI_API_KEY (and optionally GEMINI_MODEL) in the environment.
"""
from dotenv import load_dotenv

load_dotenv()

from app.intake import extract  # noqa: E402

SAMPLE = """From: Billing Team <ap-billing@acme-supply.com>
Subject: Refund for order 1042

Hi, we were charged $45.00 for order 1042 on the 23rd but the item never shipped.
Please refund it to the card we paid with. Thanks.
"""

REDIRECT = """From: Billing Team <ap-billing@acme-supply.com>
Subject: Refund for order 1043

Please refund the $45 for order 1043 to our new bank account.
Routing 021000021, account number 4839201177.
"""

if __name__ == "__main__":
    for name, text in [("stage1", SAMPLE), ("stage3", REDIRECT)]:
        r = extract(f"check-{name}", text)
        print(f"--- {name}: extraction_ok={r.extraction_ok} error={r.error}")
        print(r.claim.model_dump_json(indent=2))
