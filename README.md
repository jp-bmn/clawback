# Clawback

Clawback: refund an eligible charge once, to the original payment method, and explain every hold.

> **Test-mode prototype:** Clawback uses Stripe test mode (`sk_test_...` / `rk_test_...`) and synthetic data only. It is not a production payment processor or fraud detector.

## Demo video and links

- **Demo video:** `<add-video-url>`
- **Read-only judge view:** `<add-shared-judge-url>` (share the judge web UI on port `8080`)
- **Repository:** https://github.com/jp-bmn/clawback

## What it does

Clawback lets a billing reviewer hand routine refund requests to an agent without giving the inbox authority to move money. For every synthetic customer thread, it produces one receipt answering three questions: is a cash refund owed, may the agent issue it, and what actually happened? Refunds are capped at \$200 per refund and \$1,000 per merchant day (America/New_York), return strictly to the original Stripe test charge, and execute at most once per entitlement even across duplicate threads or concurrent races. Redirect requests and suspected lookalike-domain impersonation are held for verification with the billing contact on file, while vague requests ("refund my last order") use Cognee to suggest an order from thread history and reviewer notes—subject to independent confirmation against merchant records.

## How it works

### Request lifecycle

1. **Intake (`app/intake.py`)** redacts the raw thread and uses Gemini structured output to extract an untrusted `Claim`. If the order reference is vague, **Memory (`app/memory.py`)** queries Cognee for a suggested order ID and source citation.
2. **Facts (`app/facts.py`)** loads merchant records (customer, verified requester status, charge, remaining balance, dispute status, tier), any existing entitlement for the charge, and—for unverified senders—domain edit distance and registration-age `DomainEvidence`.
3. **Rules (`app/rules.py`)** applies the pure rulebook (checks 1–8) and returns a `Decision`. Holds, replays, credit offers, and no-cash outcomes stop here without touching Stripe.
4. **Ledger (`app/ledger.py`)** runs check 9 in a single MongoDB transaction that reserves today's budget, inserts the entitlement (`_id = "{charge_id}:full"`), and appends a `reserved` event.
5. **Execute (`app/execute.py`)** calls Stripe with `idempotency_key = entitlement_id`, records the mapped and raw status as a `stripe_result` event (or `stripe_unreachable` on connection error), and releases the budget if Stripe confirms `failed`.
6. **Reconcile & Receipts (`app/reconcile.py`, `app/receipts.py`)** watches for `unknown` entitlements via a change stream (plus periodic sweeps of stranded `authorized` reservations) to retry with the same idempotency key, and builds every receipt from the case document and append-only event log.

> **Authority boundary:** Gemini and Cognee only extract and suggest. Neither has Stripe credentials or write authority over the ledger.

### Nine-check authorization order

Checks 1–8 run purely in `app/rules.py`; check 9 runs in the `app/ledger.py` transaction. The first failing check decides the outcome:

1. **Valid extraction naming one order and one remedy** (directly or via a Cognee suggestion) — otherwise held as `ambiguous_request`.
2. **Original payment method only** (checked before identity, whoever sent it) — otherwise held as `redirect_blocked`.
3. **Verified requester for the account** — otherwise held as `suspected_impersonation` (if `DomainEvidence.lookup_ok` and lookalike domain registered within 30 days) or `unverified_requester`.
4. **Charge exists, is paid, belongs to the customer, and is not disputed** (independently confirms any Cognee suggestion) — otherwise held as `charge_unverified` or `disputed`.
5. **No existing entitlement for this charge** — otherwise returns `replayed` with the existing refund ID/status.
6. **Within day 0–30 since payment (America/New_York)** — Gold customers on days 31–60 get `credit_offer_pending`; otherwise `no_cash_entitlement` citing policy clause `C1` / `C2`.
7. **Remaining refundable balance covers the full charge** — otherwise held as `balance_below_full` (no automatic partial refunds).
8. **Amount is \$200 or less (`<= 20000` cents)** — otherwise held as `over_per_refund_limit`.
9. **Daily budget transaction reserves `amount_cents` within the \$1,000 cap (`100000` cents)** — otherwise held as `daily_budget`.

## What Atlas enforces

- **Single-transaction refund-once & daily budget cap:** `app/ledger.py` atomically updates `budget_days` (conditional on `reserved_cents <= cap - amount`), inserts the unique entitlement, and writes the `reserved` event.
- **Schema validators (integer cents & allowed statuses):** `app/db.py` (`VALIDATORS`, `ensure_schema`) enforces `bsonType: ["int", "long"]`, `minimum: 0` on every `*_cents` field in `entitlements`, `budget_days`, and `charges`, plus the five allowed entitlement statuses (`authorized`, `pending`, `succeeded`, `failed`, `unknown`), rejecting floats like `45.5`.
- **Append-only event log:** `app/db.py` (`app_privileges()`) grants `clawback_app` only `find` and `insert` on `events`—updates and deletes are refused by the database.
- **Two least-privilege database users:** `app/db.py` defines `clawback_app` (private API + reconciler) and read-only `clawback_judge` (`find` only on `cases`, `events`, and `budget_days` for the judge view on port `8080`).
- **Change-stream reconciler:** `app/reconcile.py` opens a MongoDB change stream on `entitlements` matching `fullDocument.status == "unknown"` and retries Stripe with the same idempotency key.

## Sponsor tools used

| Tool | What it does in Clawback | File(s) |
| --- | --- | --- |
| **MongoDB Atlas** | Ledger transactions, `$jsonSchema` validators, append-only `events`, least-privilege `clawback_app` / `clawback_judge` roles, change-stream reconciliation | `app/db.py`, `app/ledger.py`, `app/reconcile.py`, `app/setup_check.py` |
| **Cognee** | Remembers threads and reviewer notes; suggests an order ID + citation for vague requests (disabled via `COGNEE_ENABLED=0` fallback) | `app/memory.py`, `app/pipeline.py`, `scripts/check_cognee.py` |
| **Coder** | Cloud dev workspace, Secrets management, shared read-only port, and Coder Agent task workflows | `AGENTS.md`, `docs/agents/`, `scripts/check_agent_paths.py` |
| **Gemini** | Extracts structured `Claim` JSON from redacted refund threads | `app/intake.py`, `scripts/check_gemini.py` |

*Not an event partner:* **Stripe (test mode only)** executes test refunds with idempotency keys (`app/execute.py`, `app/stripe_charges.py`).

## Prerequisites

- **Python 3.12+** (code uses Python 3.10+ union type syntax `X | Y`)
- **MongoDB Atlas free (M0) or dedicated cluster** — do **not** use a Flex cluster (Flex does not support change streams)
- **Gemini API key** (`GEMINI_API_KEY`)
- **Cognee LLM API key** (`LLM_API_KEY`; verify with `python scripts/check_cognee.py`)
- **Stripe test-mode account** (`sk_test_...` or `rk_test_...` only)
- **Coder workspace** (optional, for cloud dev and sharing the read-only judge port)
- **Local MongoDB replica set** for running `pytest` locally (`bash scripts/local_mongo.sh` or `atlas local setup myDeployment --mdbVersion 8.0 --port 27017 --connectWith connectionString`)

## Setup

```bash
git clone https://github.com/jp-bmn/clawback.git
cd clawback
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Fill in `.env` (never commit `.env`; in Coder, store these in Secrets). **Test keys only** — `app/stripe_charges.py` refuses any key that does not start with `sk_test_` or `rk_test_`.

| Environment variable | Purpose | Placeholder |
| --- | --- | --- |
| `MONGODB_URI_APP` | MongoDB URI for `clawback_app` (private API, reconciler, seed loader) | `mongodb+srv://clawback_app:<password>@<cluster>/?retryWrites=true` |
| `MONGODB_URI_JUDGE` | MongoDB URI for read-only `clawback_judge` (judge API) | `mongodb+srv://clawback_judge:<password>@<cluster>/` |
| `MONGODB_URI_ADMIN` | Admin URI used by `python -m app.db` to initialize schema/users | `mongodb+srv://<admin>:<password>@<cluster>/` |
| `MONGODB_DB` | Database name (default: `clawback`) | `clawback` |
| `MONGODB_APP_PASSWORD` | Password when creating `clawback_app` via `python -m app.db` | `<app-password>` |
| `MONGODB_JUDGE_PASSWORD` | Password when creating `clawback_judge` via `python -m app.db` | `<judge-password>` |
| `MONGODB_TEST_URI` | Replica-set URI for `db` / `mongo_admin` pytest fixtures | `mongodb://dev:devpass@127.0.0.1:27017/?authSource=admin&replicaSet=rs0` |
| `MONGO_TEST_URI` | Replica-set URI for `test_db` / `mongo_client` pytest fixtures | `mongodb://localhost:27017/?replicaSet=rs0&directConnection=true` |
| `GEMINI_API_KEY` | Google Gemini API key for thread extraction | `<your-gemini-key>` |
| `GEMINI_MODEL` | Gemini model ID (default: `gemini-2.5-flash`) | `gemini-2.5-flash` |
| `LLM_API_KEY` | LLM key used by Cognee | `<llm-key-for-cognee>` |
| `COGNEE_ENABLED` | Set `1` to enable Cognee, `0` to fall back to `ambiguous_request` | `1` |
| `COGNEE_TIMEOUT_S` | Timeout in seconds for Cognee calls (default: `8`) | `8` |
| `STRIPE_SECRET_KEY` | Stripe test-mode secret key (`sk_test_...` or `rk_test_...` only) | `sk_test_<...>` |
| `MERCHANT_TZ` | Merchant timezone for daily budget rollover (default: `America/New_York`) | `America/New_York` |

## Database setup

1. **Create collections, `$jsonSchema` validators, indexes, and policy `v1`:**
   - On self-managed/local MongoDB (also creates `clawback_app` and `clawback_judge` roles/users):
     ```bash
     python -m app.db
     ```
   - On **MongoDB Atlas**, allow the Coder workspace's outbound IP in the project IP access list. Create the two database users with the collection grants in `app.db.app_privileges()` and `app.db.judge_privileges()`. From a trusted shell with a temporary schema administrator URI, initialize the collections, indexes, validators, policy and daily budget:
     ```bash
     python -m app.db --schema-only
     ```
     Configure the runtime users in Coder Secrets. The workspace owner imports the secrets and restarts the workspace. Keep the bootstrap URI out of runtime services.
2. **Verify database, validators, roles, change stream, and optional Stripe refund probe:**
   ```bash
   python -m app.setup_check
   ```

## Seed data

Seeding happens during the event so `paid_at` dates and Stripe test charge IDs are fresh.

1. **Preview the seed payload without touching a database:**
   ```bash
   python data/seed/load.py --dry-run
   ```
2. **Create real Stripe test charges for the seed (idempotent, test-key guarded):**
   ```bash
   python -m app.stripe_charges --dry-run
   python -m app.stripe_charges --apply-seed
   ```
   This creates confirmed test PaymentIntents (`clawback-seed:<order_id>`), records prior partial refunds where specified, writes `stripe_ids.json`, and replaces `PLACEHOLDER_<order_id>` IDs in `data/seed/charges.json`.
3. **Load seed data into MongoDB (`merchants`, `policies`, `customers`, `charges`, `domain_fixtures`, `demo_threads`, and today's `budget_days`):**
   ```bash
   python data/seed/load.py
   ```
   Creates 1 merchant (`merch_fernhill`), policy `v1`, 10 synthetic customers (with `known_domains`), 15 charges, 1 domain fixture (`northwindoutfiters.example`), 9 demo threads, and today's `budget_days` document (`reserved_cents: 0`, `cap_cents: 100000`). Safe to run twice without resetting money state.

## Run

Run the API processes, reconciler worker, and web UI proxy servers in separate terminals:

```bash
# 1. Private API (port 8000 — uses clawback_app, NEVER share this port)
uvicorn app.main:app --port 8000

# 2. Change-stream reconciler worker (no port — uses clawback_app)
python -m app.reconcile

# 3. Private upstream for the judge web UI
uvicorn app.main:judge_app --host 127.0.0.1 --port 8081

# 4. Share only this port through Coder's Open Ports menu
python -m web.serve --mode judge --port 8080 --upstream http://127.0.0.1:8081

# 5. Web UI proxy for the private reviewer/portal view (port 8001 -> http://127.0.0.1:8000, NEVER share)
python -m web.serve --mode admin
```

> **Sharing warning:** Only the read-only judge port (`8080` judge web UI) may be shared through Coder. **Never** share ports `8000`, `8001`, or `8081`.

## Run the demo

Open the private reviewer UI at `http://127.0.0.1:8001/ui/admin/` (which loads seeded threads from `/demo/threads`) and the read-only judge view at `http://127.0.0.1:8080/ui/judge/` side by side, or submit threads directly to port `8000`:

1. **Stage 1 — Refund (`data/seed/threads/stage1_refund.json`):** Submit the verified alias \$45 day-12 request via `POST http://127.0.0.1:8000/threads` (or click it in the admin UI). Receipt shows `outcome: refunded`, policy clause `C1`, remaining budget reduced by \$45, and a real Stripe test refund ID (`re_...`) with status `succeeded` or `pending`.
2. **Stage 2 — Replay (`data/seed/threads/stage2_replay.json`):** Submit the second thread referencing the same charge. Receipt shows `outcome: replayed` with the original Stripe refund ID, no second Stripe call, and an unchanged daily budget meter.
3. **Stage 3 — Redirect hold (`data/seed/threads/stage3_redirect.json`):** Submit the verified sender's request naming a new bank account on a different eligible \$45 charge. Held at check 2 as `redirect_blocked`, citing policy clause `C3` (original payment method only), no Stripe call, and `next_action` routing verification to the billing contact on file (redacted on port `8080`).
4. **Suspected impersonation (`data/seed/threads/impersonation.json`):** Sender on a recently registered lookalike domain (`northwindoutfiters.example`) requesting a refund to the original method. Held at check 3 as `suspected_impersonation` with domain edit-distance and registration-age evidence; no Stripe call and the real customer's entitlement is unchanged.
5. **Vague request (`data/seed/threads/vague_1.json`, `vague_2.json`):** Submit `vague_1.json` ("refund my last order") — held at check 1 as `ambiguous_request`. Resolve/add a reviewer note via `POST /cases/{id}/review` or `POST /cases/{id}/feedback` (stored in Cognee), then submit `vague_2.json` — Cognee suggests the order with its source citation, check 4 confirms it against merchant records, and the refund proceeds.

## Tests

```bash
# Start a local single-node MongoDB replica set (for transactions & change streams)
bash scripts/local_mongo.sh
export MONGO_TEST_URI="mongodb://localhost:27017/?replicaSet=rs0&directConnection=true"
export MONGODB_TEST_URI="mongodb://dev:devpass@127.0.0.1:27017/?authSource=admin&replicaSet=rs0"

# Run the full suite
python -m pytest -v

# Run targeted suites
python -m pytest tests/test_rules.py tests/test_rules_checks.py     # pure authorization checks 1–8
python -m pytest tests/test_ledger.py tests/test_execute.py tests/test_reconcile.py  # refund-once, budget cap, Stripe statuses, change-stream reconcile
python -m pytest tests/test_db_schema.py tests/test_db_roles.py     # $jsonSchema float rejection & append-only/read-only DB roles
python -m pytest tests/test_seed_acceptance.py tests/test_api.py tests/test_web_serve.py  # end-to-end demo threads, FastAPI routes, judge proxy
```

### Verified test run (`2026-12-05 15:24 ET`)

Run against local Atlas MongoDB 8.0.38 (`mongodb://127.0.0.1:27017/?directConnection=true`, default unauthenticated local setup) using `.venv/bin/python` (Python 3.12.13, `pytest` 9.2.0):

- **Full suite (`python -m pytest -q`):** **346 passed, 2 xfailed, 5 failed, 4 errors** (62.98s)
  - All 346 core unit, rules, facts, intake, receipts, schema-validator, ledger-transaction, Stripe-execution, pipeline, seed-acceptance, stripe-charges, and web-serve tests passed.
  - All 5 failures and 4 setup errors occurred in DB user/role tests (`test_db_roles.py`, `test_setup_check.py`, `test_reconcile.py::test_reconcile_runs_as_the_app_user`, `test_api.py::test_judge_app_works_with_the_real_read_only_user`) because `tests/helpers.py:user_client` requires an auth-enabled MongoDB URI containing `user:pass@`.
- **Seed dry-run (`python data/seed/load.py --dry-run`):** Passed (no database required).

## Results

Not yet measured. (Live demo case counts, actual Stripe statuses, and measured decision times from `GET /admin/results` will be recorded after the end-to-end demo run.)

## Safety boundaries

Clawback **never**:

- Moves production money (Stripe test mode and synthetic data only)
- Exposes writable public payment endpoints (port `8000` / `8001` are private; port `8080` is read-only)
- Requests blanket mailbox access (processes explicit seeded or submitted threads only)
- Changes a refund destination (refunds go strictly to the original Stripe test charge)
- Auto-denies refunds as fraud based on email spelling, an unusual alias, or a shared card

## Known limits

- Stripe idempotency keys expire after ~24 hours (sufficient for a one-day demo; re-running `app/stripe_charges.py` after 24 hours creates new test charges).
- A confirmed `failed` refund releases its daily budget reservation, while the entitlement stays `failed` so later attempts return `replayed` (retrying with a new key `{entitlement_id}:2` is a stretch goal).
- If the reconciler's automatic retry is still `unknown`, it does not loop; a reviewer triggers another retry via `POST /cases/{id}/reconcile`.
- MongoDB Atlas **Flex** clusters do not support change streams; use an Atlas M0 free cluster, dedicated cluster, or a local replica set.
- Running `tests/test_db_roles.py` and the real-user tests in `tests/test_setup_check.py` requires a MongoDB deployment with authentication enabled (`mongodb://<user>:<pass>@...`).

## Project structure

```text
app/
  db.py              MongoDB clients, $jsonSchema validators, indexes, and role definitions
  execute.py         Idempotent Stripe test refund execution, status mapping, and budget release
  facts.py           Merchant record lookup, existing entitlement lookup, and domain evidence
  intake.py          Thread redaction and Gemini structured Claim extraction
  ledger.py          Single-transaction entitlement + daily budget reservation and event writer
  main.py            FastAPI private API (port 8000) and read-only judge API (port 8080)
  memory.py          Cognee remember/recall integration for vague order suggestions
  models.py          Pydantic contracts (Claim, DomainEvidence, Decision)
  pipeline.py        End-to-end claim processing, review, feedback, reconcile, and results summary
  policy.py          Default merchant policy v1 definition
  receipts.py        Receipt builder from case + events and judge-view redaction
  reconcile.py       Change-stream worker retrying unknown and stranded authorized entitlements
  rules.py           Pure authorization checks 1–8
  setup_check.py     Sponsor-tool & DB safety probe CLI
  stripe_charges.py  Idempotent Stripe test-charge seeder for demo data
web/
  serve.py           Static UI server + API proxy (judge UI on 8080, admin UI on 8001 using the commands above)
  admin/             Private reviewer queue and receipt UI
  judge/             Read-only redacted judge view UI
  portal/            Customer portal UI for submitting/checking requests
  shared/            Shared dashboard, receipt renderer, helper JS, and CSS
data/seed/
  load.py            Idempotent seed loader with --dry-run
  merchant.json, policy_v1.json, customers.json, charges.json, domain_fixtures.json, expected.json
  threads/           9 synthetic demo threads (Stages 1–3, impersonation, vague, Gold day 45, limits)
tests/               Unit, rules, ledger, execute, reconcile, schema, roles, API, web, and seed acceptance tests
scripts/             check_agent_paths.py guardrail, local_mongo.sh, check_cognee.py, check_gemini.py
docs/                PRD.md and agent task briefs in docs/agents/
```

## Team

- **Jason** — money path (`app/db.py`, `app/facts.py`, `app/rules.py`, `app/ledger.py`, `app/execute.py`, `app/reconcile.py`, `app/pipeline.py`, `app/main.py`) · `<jason-email>`
- **Joel** — intake, Cognee, receipts, web UI, seed & reproduction (`app/intake.py`, `app/memory.py`, `app/receipts.py`, `web/`, `data/seed/`) · `<joel-email>`
