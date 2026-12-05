# Clawback

Clawback: refund an eligible charge once, to the original payment method, and explain every hold.

> **Test-mode prototype:** Clawback uses Stripe test mode (`sk_test_...` / `rk_test_...`) and synthetic data only. It is not a production payment processor or fraud detector.

## Demo and results

The [recorded rehearsal results](#results) cover the three stage cases and a separate reviewer-note run. The video and shared judge URL are awaiting publication.

## What it does

A billing reviewer can delegate an eligible refund to the original Stripe test charge. Automatic refunds are capped at $200. A reviewer can approve a larger eligible refund within the $1,000 daily budget, which resets on the New York calendar day. A replay of an existing entitlement reuses the reservation. Receipts distinguish the decision from the processor's reported status. Redirects and suspected impersonation go to review. For a vague request, Cognee can cite a reviewer note to suggest an order. The merchant rules check the suggestion.

The private customer portal simulates login with a seeded account picker. Keep it and the reviewer UI inside the workspace.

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

## Database controls after schema setup

The release tests verified these controls on an authenticated local MongoDB replica set. The hosted Atlas checks and their results appear under [Results](#results).

- **Single-transaction refund-once & daily budget cap:** `app/ledger.py` atomically updates `budget_days` (conditional on `reserved_cents <= cap - amount`), inserts the unique entitlement, and writes the `reserved` event.
- **Schema validators (integer cents & allowed statuses):** `app/db.py` (`VALIDATORS`, `ensure_schema`) enforces `bsonType: ["int", "long"]`, `minimum: 0` on every `*_cents` field in `entitlements`, `budget_days`, and `charges`, plus the five allowed entitlement statuses (`authorized`, `pending`, `succeeded`, `failed`, `unknown`), rejecting floats like `45.5`.
- **Append-only event log:** `app/db.py` (`app_privileges()`) grants `clawback_app` only `find` and `insert` on `events`—updates and deletes are refused by the database.
- **Two least-privilege database users:** `app/db.py` defines `clawback_app` (private API + reconciler) and read-only `clawback_judge` (`find` only on `cases`, `events`, and `budget_days` for the judge view on port `8080`).
- **Change-stream reconciler:** `app/reconcile.py` opens a MongoDB change stream on `entitlements` matching `fullDocument.status == "unknown"` and retries Stripe with the same idempotency key.

## Sponsor tools used

| Tool | What it does in Clawback | File(s) |
| --- | --- | --- |
| **MongoDB Atlas** | The Coder probes confirmed connectivity, a transaction, a change stream and role restrictions. Hosted fractional-cent validation was incomplete at rehearsal time. The recorded refund ran on local MongoDB. | `app/db.py`, `app/ledger.py`, `app/reconcile.py`, `app/setup_check.py` |
| **Cognee** | Stores reviewer feedback and review resolutions by customer. In the rehearsal it cited the original reviewer case when suggesting an order. | `app/memory.py`, `app/pipeline.py`, `scripts/check_cognee.py` |
| **Coder** | Hosted the private rehearsal, including Gemini, Cognee, Stripe test mode and the local replica set. Port 8080 is the designated judge UI for sharing. | `AGENTS.md`, `docs/agents/`, `scripts/check_agent_paths.py` |
| **Gemini** | Extracts structured `Claim` JSON from redacted refund threads | `app/intake.py`, `scripts/check_gemini.py` |

*Not an event partner:* **Stripe (test mode only)** executes test refunds with idempotency keys (`app/execute.py`, `app/stripe_charges.py`).

## Prerequisites

- **Python 3.12+** (code uses Python 3.10+ union type syntax `X | Y`)
- **MongoDB Atlas free (M0) or dedicated cluster** — do **not** use a Flex cluster (Flex does not support change streams)
- **Gemini API key** (`GEMINI_API_KEY`)
- **Cognee LLM API key** (`LLM_API_KEY`; verify with `python -m scripts.check_cognee`)
- **Stripe test-mode account** (`sk_test_...` or `rk_test_...` only)
- **Coder workspace** (optional, for cloud dev and sharing the read-only judge port)
- **Authenticated local MongoDB replica set** for running the complete test suite, including database role checks. The basic replica set started by `scripts/local_mongo.sh` supports transaction tests but does not enforce user privileges.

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
| `COGNEE_TIMEOUT_S` | Timeout in seconds for Cognee recall | `8` |
| `COGNEE_WRITE_TIMEOUT_S` | Timeout in seconds for storing reviewer notes. | `60` |
| `STRIPE_SECRET_KEY` | Stripe test-mode secret key (`sk_test_...` or `rk_test_...` only) | `sk_test_<...>` |
| `ADMIN_TOKEN` | Shared secret on the private API and private admin UI proxy. The proxy supplies it to the API server-side. | `<private-token>` |
| `ADMIN_AUTH_REQUIRED` | Require a token even if the private API starts with an empty `ADMIN_TOKEN`. | `1` |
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
2. If a previous version wrote cases, deploy the new private writer and run `python -m app.sanitize_cases` with the app credential before enabling judge reads. This removes private billing fields from historical customer and charge snapshots.
3. **Verify database, validators, roles, change stream, and optional Stripe refund probe:**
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

Open the private reviewer UI at `http://127.0.0.1:8001/ui/admin/` (which loads seeded threads from `/demo/threads`) and the read-only judge view at `http://127.0.0.1:8080/ui/judge/` side by side, or submit threads directly to port `8000` with an `Authorization: Bearer <ADMIN_TOKEN>` header when admin authentication is enabled:

1. **Stage 1 — Refund (`data/seed/threads/stage1_refund.json`):** Submit the verified alias \$45 day-12 request via `POST http://127.0.0.1:8000/threads` (or click it in the admin UI). Receipt shows `outcome: refunded`, policy clause `C1`, remaining budget reduced by \$45, and a real Stripe test refund ID (`re_...`) with status `succeeded` or `pending`.
2. **Stage 2 — Replay (`data/seed/threads/stage2_replay.json`):** Submit the second thread referencing the same charge. Receipt shows `outcome: replayed` with the original Stripe refund ID, no second Stripe call, and an unchanged daily budget meter.
3. **Stage 3 — Redirect hold (`data/seed/threads/stage3_redirect.json`):** Submit the verified sender's request naming a new bank account on a different eligible \$45 charge. Held at check 2 as `redirect_blocked`, citing policy clause `C3` (original payment method only), no Stripe call, and `next_action` routing verification to the billing contact on file (redacted on port `8080`).
4. **Suspected impersonation (`data/seed/threads/impersonation.json`):** Sender on a recently registered lookalike domain (`northwindoutfiters.example`) requesting a refund to the original method. Held at check 3 as `suspected_impersonation` with domain edit-distance and registration-age evidence; no Stripe call and the real customer's entitlement is unchanged.
5. **Vague request (`data/seed/threads/vague_1.json`, `vague_2.json`):** Submit `vague_1.json` ("refund my last order") — held at check 1 as `ambiguous_request`. Resolve/add a reviewer note via `POST /cases/{id}/review` or `POST /cases/{id}/feedback` (stored in Cognee), then submit `vague_2.json` — Cognee suggests the order with its source citation, check 4 confirms it against merchant records, and the refund proceeds.

## Tests

The PR check **Authenticated replica-set tests** runs the suite with a disposable database and fails on skipped tests. Its model and processor tests use fixtures. For protected branches, require this check and one approving review in GitHub.

```bash
# Use an authenticated disposable replica set. Its test user must be able
# to create and drop databases, custom roles and database users.
export MONGODB_TEST_URI='mongodb://<test-admin>:<password>@<host>:<port>/?authSource=admin&replicaSet=rs0'
export MONGO_TEST_URI="$MONGODB_TEST_URI"

# Run the full suite
python -m pytest -v

# Run targeted suites
python -m pytest tests/test_rules.py tests/test_rules_checks.py     # pure authorization checks 1–8
python -m pytest tests/test_ledger.py tests/test_execute.py tests/test_reconcile.py  # refund-once, budget cap, Stripe statuses, change-stream reconcile
python -m pytest tests/test_db_schema.py tests/test_db_roles.py     # $jsonSchema float rejection & append-only/read-only DB roles
python -m pytest tests/test_seed_acceptance.py tests/test_api.py tests/test_web_serve.py  # end-to-end demo threads, FastAPI routes, judge proxy
```

### Verified test run (December 5, 2026)

All **445 tests passed in 134.36 seconds** on the tree merged as `fe4650e` using Python 3.12.16, pytest 9.2.0, and an authenticated local MongoDB 8.3.3 replica set. One dependency warned about Starlette TestClient’s use of httpx. A separate run on a fresh authenticated local replica set inside Coder passed all 445 tests in 115.46 seconds with 13 warnings. The suite exercises the database roles, transaction races, missing charge state and all three demo stages. External payment and model responses in these tests use fixtures. The seed loader also passed `python data/seed/load.py --dry-run`.

## Results

Coder rehearsal on December 5, 2026 at 15:52 ET in workspace `jp-bmn/clawback`, commit `1ebdfab`. Gemini interpreted the seeded threads, Stripe processed one test refund, and an authenticated local MongoDB replica set held the ledger.

| Stage | Decision | Processor evidence | Decision time | Budget reserved / remaining |
| --- | --- | --- | ---: | --- |
| 1 · Refund | Refunded | Stripe returned `succeeded` | 2,038 ms | $45 / $955 |
| 2 · Replay | Replayed | Same refund ID as stage 1 | 861 ms | $45 / $955 |
| 3 · Redirect | Held under `redirect_blocked`, clause C3 | No Stripe result | 705 ms | $45 / $955 |

Three cases produced one refund, one replay and one hold. Across these three cases the median was 861 ms and the nearest-rank p95 was 2,038 ms, the slowest of the three. These figures describe this rehearsal. Atlas connection and role probes succeeded, but hosted validators for fractional amounts were missing. The rehearsal used the local replica-set fallback.

A separate Coder HTTP API run on commit `5da6347` used a fresh authenticated local replica set, live Gemini, Cognee with Gemini embeddings, and Stripe test mode. The first “my last order” request was held as `ambiguous_request` in 1,409 ms with no reservation. Cognee stored the reviewer note in 19,714 ms. The second request cited the first case and identified `ORD-3004` in a 2,795 ms decision. One $38 Stripe test refund succeeded, leaving $962 in that run’s daily budget.

To repeat the isolated memory check, configure generation and embedding credentials as shown in `scripts/check_cognee.py` and run `python -m scripts.check_cognee`. Notes now belong to the customer’s dataset. Re-record an older unscoped note under its customer before expecting a source citation.

## Safety boundaries

Clawback **never**:

- Moves production money (Stripe test mode and synthetic data only)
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
  main.py            Private API on 8000 and read-only judge upstream on 8081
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
