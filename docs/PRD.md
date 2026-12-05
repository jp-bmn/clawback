# Clawback — PRD & Design Doc (v4)

Dec 5, 2026 · Jason & Joel · Agentic Finance Hack, NYC

> **For agents working in this repo:** this file is the source of truth for behavior, file ownership and the README. Put it at `docs/PRD.md`. Agents may write only in `tests/`, `data/seed/` and `README.md`. Never edit files under `app/` or `web/`.

## Changes from Jason's revision

| # | Change | Sections affected |
| --- | --- | --- |
| 1 | `execute.py` now releases the budget when Stripe confirms `failed`. The Known limits section already said this should happen, but the code didn't do it. | Refund once |
| 2 | `execute.py` and `reconcile.py` append events for every Stripe result. R5 requires this, and receipts are built from events. Reserve events now carry `case_id`. | Refund once, R5 |
| 3 | The domain lookup for check 3 has an owner: `facts.py` runs the edit-distance and registration-age lookup and passes the result to `rules.py`, which stays pure. | Components, Request lifecycle, Authorization |
| 4 | `reconcile.py` runs as its own process, listed in the API and README. | API, README specification |
| 5 | Agents may now write `README.md`. The build plan already assigned the README draft to an agent, but the file rules didn't allow it. A README specification and agent prompt are added. | Working in parallel, README specification |
| 6 | The money-safety test prompt adds: failed refund releases budget, unexpected status becomes `unknown`, redirect from an unverified sender, impersonation when the lookup fails, and the vague-request flow. | Build plan |
| 7 | Seed-data rules: the Stage 3 sender is verified; the impersonation thread does not ask for a redirect, or check 2 would fire first. | Acceptance tests |
| 8 | The Stripe error import works on old and new stripe-python versions. | Refund once |
| 9 | The test that the app user can't update `events` needs a database with auth and roles. Run it against an Atlas test database, not the local replica set. | Build plan |

**Ownership:** **Jason** owns the money path (policy, facts, rules, ledger, Atlas, Stripe, reconcile, `main.py`). **Joel** owns everything around it (intake, Cognee, receipts, UI, README reproduction).

---

# Part 1 · Product requirements

## Overview

A billing lead can hand a routine refund to Clawback without giving the inbox authority to move money. Clawback refunds an eligible charge once, to the original payment method. It recognizes the same request when it arrives in a new thread, and it explains exactly why it held any other case. This is a test-mode prototype, not a production fraud detector.

**Positioning.** Moving money safely within limits is the core story, which puts us in the Payments track. The fraud-prevention story is "refuses to pay twice or to pay the wrong account," shown by a replay that leaves the budget meter untouched and by a suspected-impersonation case.

**Two sponsors, used deeply.** MongoDB Atlas holds the money: it can't pay twice, overspend or rewrite history. Cognee works out what a messy request means and gets better from reviewer notes, but it never authorizes a payment. Coder is where we build and reproduce the project.

**Prizes we target.** We claim a prize only when that tool actually runs in the demo, and we don't assume prizes stack.

| Prize | Award | Our claim |
| --- | --- | --- |
| Best Use of Atlas | $1,000 cash to the 1st place team | Core depth: transactions, schema validators, change streams, an append-only event log, a read-only judge user |
| Best Use of Cognee | 1st $1,000, 2nd $500, 3rd $250 in Cognee Cloud credits | Core, bounded: resolves which order a vague request means and learns from reviewer notes; suggests, never authorizes |
| Coder | $2,000 Visa gift card split across the team, plus a Raspberry Pi 5 (8GB) with AI HAT+ 2 for each member | Core: build, Secrets, shared port, Coder Agents writing the money-safety tests and README |
| Best Use of You.com | $1,000 in credits | Stretch only: one cited public fact on a suspected-impersonation case |
| Archil, Oasis | See the organizer page | Not claimed |

## The job and the screen

A billing reviewer starts from a synthetic customer email and needs three answers: is a cash refund owed, may the agent issue it, and what actually happened?

One queue, one receipt view. Each receipt shows:

- The requested remedy, with what the customer said kept separate from what the billing record confirms
- The verified order and charge, and the remaining refundable balance
- The policy version and clause applied
- The agent's decision, its reason and the amount
- The budget position after this case
- The Stripe test refund ID and status, if a refund was submitted

A held case shows the missing or conflicting fact and the next action, for example "verify with the billing contact on file." The judge view hides that contact's details.

| Person | What they need |
| --- | --- |
| Billing reviewer | A receipt that answers those three questions without replaying the case |
| Controller | Delegation limits the agent cannot exceed |
| Customer | The promised remedy without proving their case twice |

## Merchant rulebook

There is one fictional merchant, in USD, with one versioned policy and one full-refund entitlement per eligible charge. Clawback never makes a partial refund automatically. These are demo terms, not Stripe's rules or the event's.

| Question | Rule |
| --- | --- |
| What does the customer qualify for? | A verified, paid, undisputed order can be refunded in cash through day 30, inclusive. For Gold customers on days 31–60, inclusive, the only remedy the agent may propose is a store-credit offer pending review. An offer issues neither cash nor credit. The customer's tier comes from merchant records. A retention goal can shape an optional offer but never removes an entitlement. |
| May the agent act alone? | Only up to $200 per refund and $1,000 per merchant day (New York time). Pending reservations count toward the daily total along with completed refunds, and nothing is counted twice. An otherwise eligible case over either limit goes to review, not denial. A refund never exceeds the charge's verified remaining balance. |
| Where may money go? | Only back to the original Stripe test charge. Payout details in an email are never accepted. A redirect request is blocked, and the underlying case is held for verification. The customer is not declared ineligible. |
| What counts as evidence? | Merchant billing and processor records decide identity, the charge, the balance, dispute status and prior refunds. The demo seeds an explicit, verified link between each requester and their account. The email, a matching name and Gemini's extraction are claims, not proof of identity. An unusual email alias or a shared card is not proof of abuse. A domain lookup that fails or finds nothing counts for nothing. A lookup that finds something damning (a sender domain a few characters off a known customer's, registered within the last 30 days) marks the case suspected impersonation and blocks payment until the billing contact verifies. It never removes the real customer's entitlement. |
| What if evidence is missing? | If identity, policy, balance or processor state is unclear, the case is held with the reason. If the facts show there is no cash entitlement, the receipt cites the clause and no cash moves. No risk score or model confidence can authorize or deny a refund. |

## Release requirements

Five requirements must ship. Each one has a proof that a judge or teammate can check.

| ID | Required behavior | Proof |
| --- | --- | --- |
| R1 · Interpret | Gemini reads a seeded refund thread and extracts the claimed order, the requested remedy and the relevant quote. When the order is vague ("my last order"), Cognee suggests which order it means from thread history and past reviewer notes, and cites its source. The merchant rules check the suggestion separately. An invalid extraction, or a suggestion the records don't confirm, goes to review. | The receipt separates "customer said," "Cognee suggested (source)" and "billing record confirms." Neither the model nor Cognee has refund credentials. |
| R2 · Authorize | Positively check the destination, requester, cash clause, charge, remaining balance and both limits. All amounts are integer cents, enforced by an Atlas schema validator. | A credit-only case never becomes cash, even if Gemini proposes a refund. An eligible case over a limit is held, not called fraud. Atlas rejects a non-integer amount. |
| R3 · Refund once | Reserve the entitlement and its budget in one Atlas transaction before contacting Stripe. The operation is keyed to the entitlement, not to the email or request ID. Retries reuse the same Stripe idempotency key. | Two threads about the same entitlement produce at most one refund and one budget reservation. Two concurrent approvals cannot overspend the budget. |
| R4 · Report truthfully | Store the actual test refund ID and the status Stripe returned; any status other than pending, succeeded or failed is stored as `unknown`, with Stripe's raw status kept in the event. If the reply is lost, keep the reservation, and a change stream triggers reconciliation with the same key. A confirmed `failed` releases the budget. Never declare failure and pay again. | Receipts show only pending, succeeded, failed or unknown. No receipt is ever invented; if Stripe is unavailable, execution is marked unverified. |
| R5 · Keep the record | Every proposal, decision, Stripe result (including each reconcile attempt) and review is an event in an append-only Atlas collection. The app's database role can insert and read events but not update or delete them. The judge view on 8080 connects with a read-only database user and shows redacted receipts. | A second teammate can explain a case from its receipt without replaying it. An attempt to edit an event is refused by the database. The judge view has no write path. |

**Roles of the core tools.**

- **MongoDB Atlas** holds policies, entitlements, budget reservations, cases and the event log, and enforces the money rules at the database level.
- **Cognee** remembers threads and reviewer notes, and suggests what a vague request refers to.
- **Gemini** interprets unstructured requests. It receives redacted text only.
- **Coder** is where we build and where a teammate reproduces the project.
- **Stripe** is the test refund processor. It is not an event partner.

**Fallbacks.** If Atlas access stalls, use a local MongoDB replica set that passes the same money-safety tests, and withdraw the Atlas prize claim. If Cognee isn't resolving the demo fixture by 2:30, vague requests are held as `ambiguous_request`, and the Cognee claim is withdrawn. If a required check is unavailable, show a hold rather than weaken a rule.

## Acceptance tests

The first three tests are the on-stage demo. The rest are safety fixtures that run in `pytest`.

| Test | Expected result |
| --- | --- |
| **Stage 1: Refund.** A verified billing alias requests $45 on day 12. | Refunded with no reviewer. The receipt shows the cash-policy clause and a real Stripe test refund ID and status. An odd-looking alias that is verified does not cause a hold. |
| **Stage 2: Replay.** A new thread with a new request ID asks about the same entitlement. | Returns the existing refund ID, or the operation still in progress. No second refund and no second budget reservation. Show both threads side by side, and a budget meter that doesn't move. |
| **Stage 3: Hold.** The same verified sender asks about a different eligible $45 charge, with only the destination changed to a new account. | Held as `redirect_blocked` at check 2. Nothing is submitted to Stripe. The receipt cites the original-payment-method rule and routes verification to the billing contact on file. Neither the duplicate check nor the identity check can explain this hold. |
| **Suspected impersonation.** A sender on a domain a few characters off a known customer's domain, registered recently, asks for a refund to the original method (no redirect, so check 2 passes). | Held as `suspected_impersonation`, with the domain evidence shown. No Stripe call. The real customer's entitlement is unchanged. |
| Impersonation lookup fails | Same sender, but the registration-age lookup errors or returns nothing: held as `unverified_requester`, never `suspected_impersonation`. |
| Redirect from an unverified sender | Held as `redirect_blocked`, not as an identity hold. |
| **Vague request.** A verified customer asks to "refund my last order"; a reviewer resolves it, then a second similar thread arrives. | The first case is held for review. On the second, Cognee suggests the order and cites the reviewer note, the rules confirm it against the records, and the refund proceeds. |
| Stripe accepts, but the reply is lost | The status is stored as `unknown`; the change-stream reconciler retries with the same key and recovers the original refund. It never starts a new one. |
| Stripe returns `failed` | Entitlement status `failed`, budget reservation released, event recorded. A new thread for the same charge returns as replayed and does not call Stripe. |
| Stripe returns an unexpected status (for example `requires_action`) | Stored as `unknown`; raw status kept in the event. |
| Two eligible $45 claims race with only $45 left in the day's budget | One transaction commits; the other goes to review. A pending reservation counts against the budget. |
| Verified Gold customer, $380, day 45; Gemini proposes cash | Cash is blocked by policy. A credit offer can be recorded as pending review; nothing is issued. |
| An eligible charge over $200, an ambiguous requester, or a remaining balance below the full refund | Each case gets its own reason and no call to Stripe. A shared business card alone does not establish a refund ring. |
| A refund amount of 45.5 is written to Atlas | The schema validator rejects it. |
| The app user tries to update an event | The database refuses it. |

**Release gate.**

- The three stage cases run live.
- The safety fixtures pass.
- Joel reproduces the project from a clean checkout using the README.
- The submission reports observed case counts, actual statuses and measured time to decision.

Under 10 seconds per decision is a demo target, not a settlement promise. A held amount is not "fraud dollars saved." None of these tests are claimed as passed until they run.

## Stretch goals

None of these is required to ship. Start one small stretch only after the core tests pass, the clean-checkout run works, and the video and submission are ready. If that leaves no time, they all wait. No stretch may relax refund authorization.

| Priority | Stretch | Useful result and boundary |
| --- | --- | --- |
| First candidate | Queryable Encryption on the billing contact | The contact is stored encrypted in Atlas, not just hidden in the UI. Deepens the Atlas story with no new sponsor. |
| Later | Cognee linked-case leads | Show reviewers how separate requests share a card, address or prior exception, linked to the records. It's a lead, not a proven refund ring. |
| Later | One cited public fact via You.com | Add one sourced fact to a suspected-impersonation case. A failed lookup counts for nothing and never changes an entitlement. |
| Later | Authenticated reviewer actions | A named reviewer resolves a held case, with actor and reason recorded. No reviewer can redirect a refund, exceed the remaining balance or pay twice. Judges keep read-only access. |
| Later | Store-credit issuance | Turn an approved offer into one auditable test credit, under separate authority and with replay protection. Keep "offered," "approved" and "issued" distinct. |
| Later | Reset for a failed refund | After Stripe confirms `failed`, retry with a new idempotency key (`{entitlement_id}:2`); never on `unknown`. |

**Never stretch goals:** production money, public writable payment endpoints, blanket mailbox access, changing a refund destination, or automatic fraud denial based on how an address is spelled. Each of these would change the product's risk, not just polish it.

---

# Part 2 · Technical design

## Architecture

One FastAPI service runs a fixed path: interpret, look up the facts, check the rulebook, reserve, refund, record. Gemini sees the email; only the rules and the ledger can reach Stripe. A separate reconciler process watches for unknown results.

```
thread ─► intake (redact → Gemini → Claim, untrusted)
            │  vague order? memory (Cognee) adds suggestion + source
            ▼
         facts (merchant records, existing entitlement, domain evidence)
            │
            ▼
         rules (pure, checks 1–8) ──► held / replayed / no_cash / credit_offer ──────┐
            │ eligible refund                                                         │
            ▼                                                                         │
         ledger (one Atlas transaction: budget + entitlement + event) ─► daily_budget ┤
            │ reserved                                                                │
            ▼                                                                         │
         execute (Stripe, key = entitlement ID) ─► event ─────────────────────────────┤
            │ status unknown                                                          │
            ▼                                                                         │
         reconcile (change stream, same key) ─► event ────────────────────────────────┤
                                                                                      ▼
                                                    receipts (built from case + events)
```

Every path ends in a receipt, but only the reserved path calls Stripe. A full daily budget turns a reservation into a hold, and a replay returns the refund that already exists instead of making a new one.

## Data model

All money is integer cents. The entitlement record is the unit that gets refunded once. Its ID doubles as the Stripe idempotency key.

```python
# app/models.py — the contract, committed first
from typing import Literal
from pydantic import BaseModel

class Claim(BaseModel):          # what the customer SAID (Gemini output, untrusted)
    request_id: str
    thread_id: str
    sender_email: str
    order_ref: str | None        # as written, e.g. "my last order"
    suggested_order_id: str | None   # Cognee's suggestion, still unverified
    suggestion_source: str | None    # e.g. "reviewer note on case 17"
    remedy: Literal["refund", "credit", "unclear"]
    amount_cents: int | None
    new_destination_requested: bool
    quote: str

class DomainEvidence(BaseModel): # produced by facts.py, consumed by rules.py
    sender_domain: str
    closest_known_domain: str | None
    edit_distance: int | None
    registered_days_ago: int | None  # None = lookup failed or found nothing
    lookup_ok: bool

class Decision(BaseModel):       # what the RULES decided
    outcome: Literal["refunded", "replayed", "held",
                     "no_cash_entitlement", "credit_offer_pending"]
    reason: str
    clause_id: str | None
    policy_version: str
    amount_cents: int
    entitlement_id: str | None
    next_action: str | None
```

### MongoDB Atlas collections

| Collection | Key fields | Written by |
| --- | --- | --- |
| policies | `version`, `clauses[{id, text}]`, `effective_from` | Seed |
| customers | `_id`, `tier`, `verified_requesters[]`, `billing_contact` (private), `known_domains[]` | Seed |
| charges | `_id` (Stripe test charge ID), `customer_id`, `amount_cents`, `refunded_cents`, `disputed`, `paid_at` | Seed + execution |
| entitlements | `_id = "{charge_id}:full"`, `charge_id`, `case_id`, `amount_cents`, `day`, `status` (authorized, pending, succeeded, failed, unknown), `stripe_refund_id` | Execution, in a transaction |
| budget_days | `_id` = New York date, `reserved_cents`, `cap_cents = 100000` | Execution, in a transaction |
| cases | `request_id`, `thread_id`, `claim`, `facts`, `proposal`, `decision` | Pipeline |
| events | `case_id`, `entitlement_id`, `type`, `payload`, `at` | Pipeline, execute, reconcile and review; insert-only |

**Event types:** `proposed`, `decided`, `reserved`, `stripe_result` (payload: mapped status, raw status, refund ID), `stripe_unreachable`, `reconcile_attempt`, `budget_released`, `reviewed`.

### Rules Atlas enforces itself

Schema validators on `entitlements`, `budget_days` and `charges`: every `*_cents` field must be `int` or `long` and at least 0, and `status` must be one of the five allowed values. A float or an unplanned status is rejected on write.

Database users and roles:

| Database user | Can do | Used by |
| --- | --- | --- |
| `clawback_app` | Read and write all collections except `events`; insert and find only on `events` | The API on port 8000 and the reconciler |
| `clawback_judge` | Find only, on `cases`, `events` and `budget_days` | The redacted judge view on port 8080 |

On the Atlas free tier, a change to a custom role can take up to 30 seconds to apply. Create both users during setup.

## Components

Jason owns the money path: policy, facts, rules, ledger, Atlas, Stripe and reconcile. Joel owns everything around it: intake, Cognee, receipts, the UI and the README reproduction. Each file has one owner, and nobody edits the other's files.

| Module | Does | Owner |
| --- | --- | --- |
| `app/intake.py` | Redacts the thread, then Gemini structured output turns it into a `Claim`; invalid output becomes a hold | Joel |
| `app/memory.py` | Cognee: remembers threads and reviewer notes; fills `suggested_order_id` and `suggestion_source` | Joel |
| `app/facts.py` | Looks up the verified requester, charge, balance, dispute status, tier and any existing entitlement for the charge. For an unverified sender, compares the sender's domain against `known_domains` (edit distance) and looks up its registration age, returning `DomainEvidence`. A failed lookup sets `lookup_ok = false`. | Jason |
| `app/rules.py` | Applies the rulebook to the claim and facts and returns a `Decision`; pure functions, no I/O | Jason |
| `app/ledger.py` | Atlas transaction that reserves the entitlement and budget and appends the `reserved` event | Jason |
| `app/execute.py` | Stripe test refund with an idempotency key; status mapping; budget release on `failed`; result events | Jason |
| `app/reconcile.py` | Separate process: change stream on entitlements with status `unknown`; retries with the same key; logs each attempt as an event | Jason |
| `app/receipts.py` | Builds the receipt from the case and its events | Joel |
| `app/main.py` | FastAPI routes | Jason (only Jason edits it) |
| `web/` | Queue and receipt view; redacted judge view on 8080 | Joel |
| `data/seed/` | Merchant, policy v1, customers (with `known_domains`), Stripe test charges, demo threads | Joel, with a Coder Agent |
| `tests/` | Rule tests, replay, race, lost-reply, failed-refund, validator and role tests | Coder Agent, reviewed by Jason |
| `README.md` | Setup, run, test and demo instructions (see README specification) | Coder Agent, reviewed by Joel |

## Request lifecycle

1. `intake` redacts the thread and extracts the `Claim`, which is untrusted. If the order is vague, `memory` adds Cognee's suggestion and its source.
2. `facts` loads the merchant records, any existing entitlement for the charge and, for an unverified sender, the domain evidence.
3. `rules` decides. Holds, replays and no-cash outcomes stop here, with no Stripe call.
4. For a refund, `ledger` reserves the entitlement and the budget in one transaction. If two threads race, the duplicate-key error on the entitlement is the safety net.
5. `execute` calls Stripe with the entitlement ID as the idempotency key, records the status and appends an event. A confirmed `failed` releases the budget. An `unknown` status is picked up by `reconcile`.
6. Every step appends an event, and `receipts` builds the receipt from the case and its events.

## Authorization

Money moves only when every check below passes, in order. The first check that fails decides the outcome and writes its reason and next action on the receipt. Gemini's proposed remedy is recorded beside the decision but never changes it.

| # | Check (from merchant records, not the email) | If it fails | Next action on the receipt |
| --- | --- | --- | --- |
| 1 | Extraction is valid and names one order and one remedy, directly or through a Cognee suggestion | Held: `ambiguous_request` | A reviewer picks the order; the note goes to Cognee |
| 2 | The refund goes back to the original payment method (checked first, whoever sends it) | Held: `redirect_blocked` | Verify with the billing contact on file; the refund can go only to the original method |
| 3 | The sender is a verified requester for this account | Held: `suspected_impersonation` if `DomainEvidence.lookup_ok` and the sender's domain is a few characters off a `known_domains` entry and was registered within 30 days; otherwise `unverified_requester` | Verify with the billing contact on file |
| 4 | The charge exists, is paid, belongs to this customer and isn't disputed (this also confirms any Cognee suggestion) | Held: `charge_unverified` or `disputed` | Check the charge in Stripe |
| 5 | `facts` found no existing entitlement for this charge | Replayed: return the existing refund ID and status | None |
| 6 | Day 0–30 since payment (New York time) | Gold, day 31–60: `credit_offer_pending`; otherwise `no_cash_entitlement`, with the clause cited | Reviewer decides on the credit offer |
| 7 | The remaining balance covers the full refund | Held: `balance_below_full` | Review; no automatic partial refunds |
| 8 | Amount is $200 or less | Held: `over_per_refund_limit` | Review |
| 9 | The ledger transaction reserves the budget (pending reservations count) | Held: `daily_budget` | Review, or wait for tomorrow's budget |

Checks 1–8 live in `rules.py` and use only the claim and the facts passed in. Check 9 is the ledger transaction. If Gemini times out or returns invalid JSON, check 1 fails and the case is held. A domain lookup that fails or finds nothing never triggers check 3's impersonation label. A shared card or an odd-looking alias never appears among these checks.

## Refund once

One Atlas transaction plus Stripe's idempotency key makes paying twice impossible. The transaction reserves the entitlement and the budget together, so a crash can't leave one without the other.

1. **Reserve in one transaction.** A conditional `$inc` on today's budget matches only while `reserved_cents + amount <= cap`. In the same transaction, the entitlement is inserted and a `reserved` event is appended. If two claims race, one commits; the driver retries the other, which then fails the budget condition.
2. **Replays can't slip through.** `facts` usually catches a replay first. If two threads race past it, the entitlement insert hits a duplicate `_id`, the transaction aborts, and nothing is reserved.
3. **Call Stripe** with `idempotency_key = entitlement_id`. A retry with the same key returns the original refund.
4. **Record exactly what came back,** as an event and on the entitlement. Any status other than pending, succeeded or failed is stored as `unknown`. A connection error is also `unknown`, and the reservation is kept.
5. **Release on a confirmed failure.** If Stripe returns `failed`, decrement the day's budget by the amount and append a `budget_released` event. The entitlement stays `failed`.
6. **Reconcile from a change stream.** `reconcile.py` watches for entitlements that become `unknown` and retries with the same key. If the retry is also unknown, nothing changes on the document, so the stream doesn't loop; a reviewer can trigger another attempt with `POST /cases/{id}/reconcile`.

```python
# app/ledger.py, app/execute.py, app/reconcile.py — core shape
import stripe
from pymongo.errors import DuplicateKeyError

try:                                     # stripe-python moved error classes over versions
    from stripe import APIConnectionError
except ImportError:
    from stripe.error import APIConnectionError

CAP_CENTS = 100_000                      # $1,000 per merchant day
KNOWN = {"pending", "succeeded", "failed"}

def event(db, case_id, ent_id, type_, payload, s=None):
    db.events.insert_one({"case_id": case_id, "entitlement_id": ent_id,
                          "type": type_, "payload": payload, "at": now()}, session=s)

def reserve(client, db, case_id, ent_id, charge_id, amount_cents, day):
    def txn(s):
        got = db.budget_days.find_one_and_update(   # day docs are seeded at startup
            {"_id": day, "reserved_cents": {"$lte": CAP_CENTS - amount_cents}},
            {"$inc": {"reserved_cents": amount_cents}}, session=s)
        if not got:
            return "daily_budget"
        db.entitlements.insert_one({"_id": ent_id, "charge_id": charge_id,
            "case_id": case_id, "amount_cents": amount_cents, "day": day,
            "status": "authorized"}, session=s)
        event(db, case_id, ent_id, "reserved", {"amount_cents": amount_cents}, s)
        return "reserved"
    try:
        with client.start_session() as s:
            return s.with_transaction(txn)          # retries transient write conflicts
    except DuplicateKeyError:
        return "replayed"                           # transaction aborted; nothing reserved

def execute(db, ent):
    try:
        r = stripe.Refund.create(charge=ent["charge_id"],
                                 amount=ent["amount_cents"],
                                 idempotency_key=ent["_id"])
        raw, refund_id = r.status, r.id
        status = raw if raw in KNOWN else "unknown"
        event(db, ent["case_id"], ent["_id"], "stripe_result",
              {"status": status, "raw_status": raw, "refund_id": refund_id})
    except APIConnectionError:
        status, refund_id = "unknown", None
        event(db, ent["case_id"], ent["_id"], "stripe_unreachable", {})
    db.entitlements.update_one({"_id": ent["_id"]},
        {"$set": {"status": status, "stripe_refund_id": refund_id}})
    if status == "failed":
        db.budget_days.update_one({"_id": ent["day"]},
            {"$inc": {"reserved_cents": -ent["amount_cents"]}})
        event(db, ent["case_id"], ent["_id"], "budget_released",
              {"amount_cents": ent["amount_cents"]})

def reconcile(db):                                  # run as its own process
    pipeline = [{"$match": {"fullDocument.status": "unknown"}}]
    with db.entitlements.watch(pipeline, full_document="updateLookup") as stream:
        for change in stream:
            doc = change["fullDocument"]
            event(db, doc["case_id"], doc["_id"], "reconcile_attempt", {})
            execute(db, doc)                        # same key, so it can't pay twice
```

**Known limits.**

- Stripe idempotency keys expire after about 24 hours, which is fine for a one-day demo.
- A confirmed `failed` refund releases its budget, but the entitlement stays, so later attempts on that charge come back as replayed. Fixing that takes a human reset with a new key (`{entitlement_id}:2`), only after Stripe confirms `failed` and never on `unknown`. This is a stretch goal.
- If the reconciler's retry is also unknown, it doesn't retry again on its own; a reviewer uses `/reconcile`.
- Use an Atlas free cluster, not Flex: Flex clusters don't support change streams.

## API

Three processes keep the write path private. The full API runs on port 8000 and is never shared. The reconciler runs as a background worker with no port. A read-only judge view runs on port 8080, and only that port is shared through Coder. It serves redacted receipts only and connects as the read-only `clawback_judge` database user.

| Method | Path | Port | Returns |
| --- | --- | --- | --- |
| POST | `/threads` | 8000 | Case and receipt for a seeded thread `{thread_id, raw_text}` |
| POST | `/cases/{id}/reconcile` | 8000 | The case after retrying Stripe with the same idempotency key |
| POST | `/cases/{id}/review` | 8000 | The case with the reviewer action and reason recorded; can't redirect or exceed the balance |
| GET | `/queue` | 8080, redacted | Cases newest first, with outcome and reason |
| GET | `/receipts/{id}` | 8080, redacted | One receipt: said vs. suggested vs. confirmed, clause, decision, budget position, Stripe status |
| GET | `/budget/today` | 8080 | Reserved and remaining cents for today (New York time) |

## Sponsor tools

Five tools run in the core build. Each one is checked right away, so a blocked setup switches to its fallback early instead of at 3 PM.

| Tool | Used for | Check right now | Fallback |
| --- | --- | --- | --- |
| MongoDB Atlas (free cluster) | Ledger, transactions, validators, change streams, the event log, both database users | Cluster reachable from the workspace; one transaction commits; a change stream opens | Local MongoDB replica set; withdraw the Atlas claim |
| Cognee | Remembers threads and reviewer notes; suggests which order a vague request means | One remember and recall round-trip with the LLM key it needs | Vague requests held as `ambiguous_request` from 2:30; withdraw the Cognee claim |
| Coder | Workspaces, Secrets, shared port 8080, Coder Agents writing the money-safety tests and README | Workspace running; team name given at the Coder table | None; required for the Coder track |
| Gemini | Redacted thread to `Claim`, structured JSON output | One extraction returns valid JSON | Case held as `ambiguous_request` |
| Stripe (test mode, not a partner) | Refunds on seeded test charges | One test refund created with an idempotency key; `APIConnectionError` imports | Execution marked unverified; no invented receipt |

You.com is a stretch goal only. Archil, Nimble and Oasis are out of scope. The submission lists only the tools that actually ran.

## Build plan

Get one real test refund through early, then build the replay and hold around it, and freeze at 3:30.

| Time | Jason (policy, facts, rules, ledger, Atlas, Stripe, reconcile) | Joel (intake, Cognee, receipts, UI, reproduction) | Coder Agents |
| --- | --- | --- | --- |
| 12:30–1:00 | Setup checks now: Atlas transaction and change stream smoke test, validators, both database users; one real Stripe test refund with an idempotency key | Gemini extraction check; Cognee remember and recall round-trip; team name at the Coder table if it isn't done | Seed data in `data/seed/`, including the impersonation and vague-request threads (seed rules below) |
| 1:00–1:30 | `facts.py` (including the existing entitlement and domain evidence), `rules.py` with checks 1–8 | `intake.py` with redaction, receipt model | Money-safety tests in `tests/` (prompt below) |
| 1:30–2:00 | Merge #1 over lunch: Stage 1 works end to end | | Tests run against the merged code |
| 2:00–3:30 | `ledger.py` transaction, `execute.py`, `reconcile.py`; stages 2 and 3 | `memory.py` and the vague-request fixture (cutoff 2:30); queue, receipts, redacted judge view on 8080 | Fix failing fixtures; write the README (prompt below) |
| 3:30–4:00 | Freeze. Bug fixes only | Run the README from a clean workspace | Fix README gaps found in the clean run |
| 4:00–4:30 | Record the video; check that the repo and video links open; submit by 4:30 PM ET | Fill in the submission: what was built, which tools ran, names and emails | none |

**Seed-data rules (for the seed agent):**

- Stage 1 and Stage 3 senders are verified requesters on the same customer. Stage 3 asks for a different eligible $45 charge and clearly names a new bank account for the payout.
- The impersonation sender's domain is one or two characters off a `known_domains` entry and asks for a refund to the original method. It must not request a redirect, or check 2 would hold it first. Include a fixture value for the registration age so the demo doesn't depend on a live lookup.
- The vague-request customer has at least two orders, so "my last order" is genuinely ambiguous until the reviewer note exists.
- Seed `budget_days` for today's New York date, and seed all Stripe test charges during the event.

**Coder Agent prompt for the money-safety tests** (start once `ledger.py` and `execute.py` exist):

> Read docs/PRD.md, app/models.py, app/rules.py, app/ledger.py, app/execute.py and app/reconcile.py. Write pytest tests in tests/test_money_safety.py against a local MongoDB replica set (transactions need one): (1) two threads for the same entitlement produce one Stripe refund and one budget reservation; (2) two eligible $45 claims race with $45 of budget left, and exactly one transaction commits; (3) Stripe accepts but the client raises APIConnectionError, the status becomes unknown, and reconcile's retry with the same idempotency key returns the original refund; (4) a Gold day-45 case never calls Stripe even if the proposal says refund; (5) inserting amount_cents = 45.5 is rejected by the schema validator; (6) Stripe returns "failed": entitlement is failed, the budget reservation is released, a budget_released event exists, and a second thread does not call Stripe; (7) Stripe returns "requires_action": status is stored as unknown and the raw status is in the event. In tests/test_rules.py, test rules.py directly: (8) a redirect from an unverified sender is held as redirect_blocked; (9) a lookalike domain registered within 30 days is held as suspected_impersonation; (10) the same sender with lookup_ok = false is held as unverified_requester; (11) a Cognee suggestion that doesn't match a charge owned by the customer is held. In tests/test_roles.py, against the Atlas test database using the clawback_app user from the environment: (12) updating a document in events is refused; skip this test with a clear reason if those credentials aren't set. Mock Stripe. Run the tests, commit, and list any that fail with the reason. Don't edit app/ or web/ files.

**Working in parallel:** one owner per file, and only Jason edits `main.py`. Agents write only in `tests/`, `data/seed/` and `README.md`. Push meaningful milestones every 20–30 minutes, not one final dump.

## README specification

The README is how a judge and Joel reproduce the project from a clean checkout (release gate). A Coder Agent writes it from this spec and the code as it exists. It must describe only what actually runs: no planned features, no unrun tests claimed as passing.

**Coder Agent prompt for the README** (start at 2:00, rerun after the clean-workspace test at 3:30):

> Read docs/PRD.md (especially "README specification"), app/, web/, data/seed/, tests/ and any requirements or pyproject file. Write README.md with exactly the sections listed in the spec, in that order. Take every command, environment variable, port and file path from the code, not from the PRD; if the PRD and code disagree, follow the code and list the mismatch at the end of your reply. Run every setup and test command you document in a clean shell and fix any that fail. Include real test results (pass/fail counts) only from a run you performed. Never include secrets, connection strings with passwords, or real keys; use placeholders. Edit only README.md. Commit and list anything you could not verify.

**Required sections, in order:**

1. **Title and one-line pitch.** "Clawback: refund an eligible charge once, to the original payment method, and explain every hold." State that it is a test-mode prototype using Stripe test mode and synthetic data only.
2. **Demo video and links.** Video URL, read-only judge view URL (port 8080), repo URL.
3. **What it does.** Three to five sentences: the three answers a billing reviewer gets, the $200 / $1,000 limits, original-payment-method only, refund once, suspected impersonation, vague requests resolved with Cognee and confirmed by the rules.
4. **How it works.** The six-step request lifecycle and the nine-check authorization order as short numbered lists. Note that Gemini and Cognee only suggest and have no refund credentials.
5. **What Atlas enforces.** Transactions (refund once, budget cap), schema validators (integer cents, allowed statuses), the append-only events collection, the two database users, and the change-stream reconciler. One line each, with the file where it lives.
6. **Sponsor tools used.** A table: tool, what it does in Clawback, file(s) where it runs. List only tools that actually ran in the demo (MongoDB Atlas, Cognee, Coder, Gemini, plus You.com only if it shipped). Stripe is listed separately as "test mode, not an event partner." If a fallback replaced a tool (local replica set for Atlas, holds instead of Cognee), say so.
7. **Prerequisites.** Python version; an Atlas free cluster (not Flex, which lacks change streams); a Gemini API key; whatever LLM key Cognee needs; a Stripe test account; a Coder workspace if used; a local MongoDB replica set for tests.
8. **Setup.** Clone, create a virtual environment, install dependencies, and an environment-variable table with name, purpose and placeholder for each variable the code reads (for example `MONGODB_URI_APP`, `MONGODB_URI_JUDGE`, `GEMINI_API_KEY`, Cognee's key, `STRIPE_SECRET_KEY` as `sk_test_...`). State that only test keys are allowed.
9. **Database setup.** Commands or steps to create the schema validators, the `clawback_app` and `clawback_judge` users and roles, and the seed `budget_days` document. Note that role changes on the free tier can take about 30 seconds to apply.
10. **Seed data.** The command that loads `data/seed/` into Atlas and creates the Stripe test charges, and what gets created (merchant, policy v1, customers with known domains, charges, demo threads). Note that seeding happens during the event.
11. **Run.** Commands to start the private API on port 8000, the reconciler worker and the read-only judge view on port 8080, and a warning that only 8080 may be shared.
12. **Run the demo.** Exact commands or clicks for Stage 1 (refund), Stage 2 (replay), Stage 3 (redirect hold), the suspected-impersonation case and the vague-request case, and what each receipt should show.
13. **Tests.** The `pytest` commands (money-safety, rules, roles), what each test proves, and the pass/fail/skip counts from the agent's own run with the date and time.
14. **Results.** Observed case counts by outcome, actual Stripe statuses and measured time to decision from the demo run. Leave as "not yet measured" until real numbers exist.
15. **Safety boundaries.** The "never" list: no production money, no writable public endpoints, no blanket mailbox access, no changing a refund destination, no automatic fraud denial based on address spelling.
16. **Known limits.** Copy the Known limits from this PRD plus any fallback in use.
17. **Project structure.** A short tree of `app/`, `web/`, `data/seed/`, `tests/`, `docs/` with one line per module.
18. **Team.** Jason and Joel, with contact emails (filled in by a human, not the agent).

## Risks and open questions

| Risk | Mitigation |
| --- | --- |
| Atlas setup or network access stalls | Local MongoDB replica set that passes the same money-safety tests; withdraw the Atlas claim |
| Cognee needs more setup than expected or resolves the wrong order | Rule check 4 confirms every suggestion against the records; cutoff at 2:30, then vague requests are held |
| The registration-age lookup is slow or blocked at the venue | Demo fixture carries the registration age; a failed live lookup counts for nothing and holds as `unverified_requester` |
| Joel is overloaded (intake, Cognee, receipts, UI, README) | Coder Agents take seed data, tests and the README; Cognee is the first thing cut |
| Stripe is unreachable during the live demo | Receipt shows execution unverified; the backup video covers the demo |
| Gemini returns invalid JSON | Case held as `ambiguous_request`; the rules don't depend on the model |
| Gemini misses `new_destination_requested` on Stage 3 | Seed Stage 3 with an unmistakable payout request; a rules fixture covers the flag |
| A confirmed failed refund blocks its entitlement | Budget is released; a human reset with a new key is a stretch goal |
| The reconciler process isn't running during the demo | README lists it as a required process; `/reconcile` is the manual fallback |
| README drifts from the code | README agent takes commands from the code and reruns them; clean-workspace run at 3:30 |
| Stretch work eats the final hour | Hard freeze at 3:30; no stretch work before the gate passes |

**Open questions**

- Which LLM provider does Cognee need for `remember`, and can it use our Gemini key?
- Do the Atlas and Cognee prizes need anything specific in the submission?
- Does seeding Stripe test charges before 11:00 count as building outside the event? Seed during the event to be safe.

**Sources:** Organizer rules and prizes · Event and tracks · Coder participant handout · Coder Agents docs · Atlas free cluster limits · Atlas trigger and change stream limits · Cognee · Hermes's PRD v2 (rulebook and acceptance tests) · Joel's reviews
