# Instructions for coding agents (Coder Agents)

Read this file and `docs/PRD.md` before doing anything. Then read the task file you were given in `docs/agents/`.

## Where you may write

| You may edit | You must never edit |
| --- | --- |
| `tests/` (except `tests/conftest.py` unless your task says so), `data/seed/`, `README.md` | `app/`, `web/`, `docs/`, `scripts/`, `AGENTS.md`, `OWNERS.md`, `requirements.txt`, `.env*` |

If your task seems to need a change outside your paths, stop and list the change you need in your final reply. Don't make it. `python -m scripts.check_agent_paths` fails the merge if you write anywhere else.

## Ground rules

- **Money safety comes first.** Never weaken a rule in `docs/PRD.md` to make a test pass. A failing test is a useful result: report it with the reason.
- **Test mode only.** Never use or write a live Stripe key (`sk_live_...`), production data or real personal data. Seed data is synthetic.
- **No secrets in the repo.** Read keys from the environment (`.env.example` lists the names). Never print, log or commit a key or a connection string with a password.
- **All money is integer cents.** Never write a float amount.
- **Don't claim what you didn't run.** Report only test results from runs you performed, with pass/fail/skip counts.
- **Small commits.** Commit after each working piece with a clear message. Don't rewrite history.

## Commands

```bash
pip install -r requirements.txt
python -m pytest                      # all tests; DB tests skip without MONGO_TEST_URI
bash scripts/local_mongo.sh           # local single-node replica set for transaction tests
export MONGO_TEST_URI="mongodb://localhost:27017/?replicaSet=rs0&directConnection=true"
python -m scripts.check_agent_paths   # confirm you only touched allowed paths
```

## Test helpers already provided (`tests/conftest.py`)

- `fake_stripe`: replaces `stripe.Refund.create`. Honors idempotency keys like Stripe does (same key returns the same refund). Script the next results with `fake_stripe.script("connection_error", "succeeded")`. Supported results: `succeeded`, `pending`, `failed`, `requires_action`, `canceled`, `connection_error`. Inspect `fake_stripe.calls` and `fake_stripe.refunds`.
- `test_db`: a fresh database on `MONGO_TEST_URI` per test, dropped afterwards. Skips the test if `MONGO_TEST_URI` isn't set.
- `mongo_client`: the client behind `test_db`, for transactions.
- `today_budget(test_db, reserved_cents=0)`: inserts today's `budget_days` document (New York date, cap 100000).

## Final reply format

1. What you created or changed (paths).
2. Commands you ran and their results (counts).
3. Anything that failed or that you couldn't verify, with the reason.
4. Any change you need outside your allowed paths.
