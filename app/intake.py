"""Intake: redact a thread, then ask Gemini for a Claim. Owner: Joel.

Everything this module returns is untrusted. It never touches money, Atlas or Stripe.

Flow (docs/PRD.md, "Request lifecycle" step 1):
1. Pull the sender from the From: header before anything is redacted.
2. Redact card, bank, routing, IBAN and phone numbers and other email addresses.
3. If payout details were found, flag new_destination_requested ourselves
   (backup for Stage 3 in case Gemini misses it).
4. Send only the redacted text to Gemini with a JSON schema.
5. Any failure (timeout, bad JSON, bad values) returns remedy="unclear" and
   order_ref=None, which rules.py check 1 turns into an ambiguous_request hold.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass
from typing import Callable

from pydantic import BaseModel, Field, StrictBool, StrictInt, ValidationError

from app.models import Claim

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

# --- Redaction -------------------------------------------------------------

FROM_HEADER = re.compile(r"^from:.*?([\w.+-]+@[\w-]+(?:\.[\w-]+)+)", re.I | re.M)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")
PHONE = re.compile(r"(?<!\d)\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(?!\d)")
LONG_NUMBER = re.compile(r"(?<![\w.])(?:\d[ -]?){8,18}\d(?![\w.])")  # 9-19 digits
SHORT_NUMBER = re.compile(r"(?<!\bORD-)(?<![\w.])\d{4,8}(?![\w.])", re.I)
# Phrases that mean "send the money somewhere". Kept narrow on purpose so a line
# like "I paid with my bank card for order 1042" doesn't trigger a redirect flag.
ORDER_ID = re.compile(r"\bORD-[A-Z0-9_-]*\d[A-Z0-9_-]*\b", re.I)
NUMBERED_ORDERS = re.compile(
    r"\borders?\s+#?(\d+)\s*(?:and|or|/)\s*(?:order\s+)?#?(\d+)\b", re.I)
PAYOUT_PHRASE = re.compile(
    r"\b(account (?:number|no\.?|#)|acct|routing|iban|swift|bic|sort code|"
    r"wire (?:it|the|to)|new (?:bank )?account|bank account|send (?:it|the refund|the money) to)\b",
    re.I,
)


@dataclass
class Redaction:
    text: str
    payout_details_found: bool


def redact(body: str) -> Redaction:
    """Redact sensitive numbers line by line. Flags payout details when a payout
    phrase and a redacted number share a line, or an IBAN appears anywhere."""
    payout = False
    pending_account = False
    out_lines = []
    for line in body.splitlines():
        # Bank forms often put the number on the next line, sometimes after a blank.
        payout_label = PAYOUT_PHRASE.search(line)
        payout_line = payout_label is not None or pending_account
        if line.strip():
            pending_account = bool(payout_label and re.fullmatch(
                r"\s*(?:number|no\.?)?\s*[:#.]?\s*", line[payout_label.end():], re.I))
        if IBAN.search(line):
            payout = True
            line = IBAN.sub("[IBAN_REDACTED]", line)
        line = EMAIL.sub("[EMAIL_REDACTED]", line)
        if payout_line:
            line, n_long = LONG_NUMBER.subn("[ACCOUNT_REDACTED]", line)
            line, n_short = SHORT_NUMBER.subn("[ACCOUNT_REDACTED]", line)
            if n_long or n_short:
                payout = True
        line = PHONE.sub("[PHONE_REDACTED]", line)
        line = LONG_NUMBER.sub("[NUMBER_REDACTED]", line)
        out_lines.append(line)
    return Redaction("\n".join(out_lines), payout)


def sender_from(raw_text: str) -> str:
    m = FROM_HEADER.search(raw_text)
    return m.group(1).lower() if m else ""


# --- Gemini extraction -----------------------------------------------------


class Extraction(BaseModel):
    """The fields Gemini fills. request_id, thread_id and sender come from the thread."""

    order_ref: str | None
    remedy: str
    amount_cents: StrictInt | None = Field(ge=0)
    new_destination_requested: StrictBool
    quote: str


PROMPT = """You extract facts from a customer email to a merchant's billing team.
Return JSON only. Do not decide whether a refund is owed.

Fields:
- order_ref: the order number or the customer's exact words for the order
  (for example "my last order"). If the request names several orders, include
  all of their IDs in order_ref. Never pick one. null if no order is mentioned.
- remedy: "refund" for money back, "intro_guarantee" for the introductory money-back guarantee,
  "credit" for store credit, "unclear" otherwise.
- amount_cents: the amount the customer asks for, in integer cents. null if none.
- new_destination_requested: true if the customer asks for money to go anywhere
  other than the original payment method (new card, bank account, wire, PayPal,
  redacted account details).
- quote: one short sentence copied from the email that states the request.

Email (sensitive numbers are already redacted):
---
{email}
---"""

LLM = Callable[[str], str]  # prompt -> JSON text; injectable for tests


def _gemini(prompt: str) -> str:
    from google import genai
    from google.genai import types

    client = genai.Client()  # reads GEMINI_API_KEY from the environment
    resp = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=Extraction,
            temperature=0,
        ),
    )
    return resp.text


@dataclass
class IntakeResult:
    claim: Claim
    redacted_text: str
    extraction_ok: bool
    error: str | None = None


def _normalize(x: Extraction) -> Extraction:
    remedy = x.remedy.strip().lower()
    x.remedy = remedy if remedy in ("refund", "intro_guarantee", "credit") else "unclear"
    x.quote = x.quote.strip()[:300]
    if x.order_ref is not None and not x.order_ref.strip():
        x.order_ref = None
    return x


def extract(thread_id: str, raw_text: str, llm: LLM | None = None) -> IntakeResult:
    """Turn a raw thread into an untrusted Claim. Never raises."""
    sender = sender_from(raw_text)
    red = redact(raw_text)
    request_id = str(uuid.uuid4())
    try:
        text = (llm or _gemini)(PROMPT.format(email=red.text))
        x = _normalize(Extraction.model_validate(json.loads(text)))
        # Preserve ambiguity when a model selects only one of several explicit order IDs.
        explicit_orders = [m.upper() for m in ORDER_ID.findall(red.text)]
        for pair in NUMBERED_ORDERS.findall(red.text):
            explicit_orders.extend(pair)
        explicit_orders = list(dict.fromkeys(explicit_orders))
        if len(explicit_orders) > 1:
            x.order_ref = " / ".join(explicit_orders)
        claim = Claim(
            request_id=request_id,
            thread_id=thread_id,
            sender_email=sender,
            order_ref=x.order_ref,
            remedy=x.remedy,
            amount_cents=x.amount_cents,
            new_destination_requested=x.new_destination_requested or red.payout_details_found,
            quote=x.quote,
        )
        return IntakeResult(claim, red.text, extraction_ok=True)
    except (ValidationError, ValueError, TypeError, json.JSONDecodeError) as e:
        err = f"invalid extraction: {e.__class__.__name__}"
    except Exception as e:  # timeout, auth, network: still a hold, never a crash
        err = f"gemini unavailable: {e.__class__.__name__}"
    claim = Claim(
        request_id=request_id,
        thread_id=thread_id,
        sender_email=sender,
        order_ref=None,
        remedy="unclear",
        amount_cents=None,
        new_destination_requested=red.payout_details_found,
        quote="",
    )
    return IntakeResult(claim, red.text, extraction_ok=False, error=err)
