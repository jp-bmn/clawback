# Seed data

Synthetic data for the Clawback demo. Fictional merchant (Fernhill Goods Co.), USD, Stripe test mode only. Task spec: `docs/agents/seed.md`.

| File | Contents |
| --- | --- |
| `merchant.json` | One merchant |
| `policy_v1.json` | Policy v1, clauses C1-C5: cash through day 30, Gold credit offer days 31-60, original payment method only, agent limits ($200 per refund, $1,000 per day), no automatic partial refunds |
| `customers.json` | 10 customers with `tier`, `verified_requesters`, `known_domains` and a synthetic `billing_contact`. `cust_acme` (`acme-supply.com`) has an odd-looking verified alias |
| `charges.json` | 15 charges in integer cents, `_id` = `PLACEHOLDER_<order_id>`, with `days_ago` (and a `paid_at` that the loader recomputes) |
| `threads/*.json` | One thread per case, each `{thread_id, case, raw_text}` with `raw_text` starting `From:` |
| `domain_fixtures.json` | Registration age for the impersonation domain, so the demo needs no live lookup |
| `expected.json` | Answer keys per thread (expected outcome, reason, order). For tests and demos only; never loaded into the database and never read by the app |
| `load.py` | Loader: `MONGODB_URI_APP`, `MONGODB_DB` (default `clawback`), `--dry-run` |

## Cases

| Thread file | Sender | Order | Expected |
| --- | --- | --- | --- |
| `stage1_refund` | verified plus-alias at `acme-supply.com` | ORD-1001, $45, day 12 | refunded (C1) |
| `stage2_replay` | second verified requester, same customer | ORD-1001 | replayed; budget unchanged |
| `stage3_redirect` | same sender as Stage 1; names a new bank account | ORD-1002, $45, day 9 | held: `redirect_blocked` (C3) |
| `impersonation` | `northwindoutfiters.example`, one edit from `northwindoutfitters.example`, registered 6 days ago (fixture); no redirect | ORD-2001, $60 | held: `suspected_impersonation` |
| `vague_1` | Priya, Tidewater Books (2 orders) | "my last order" | held: `ambiguous_request`; the reviewer note is in `expected.json` |
| `vague_2` | Marcus, Tidewater Books (2 orders) | "my last order" -> ORD-3004, $38 | refunded once Cognee suggests it from the note |
| `gold_day45` | Gold, Brightwater Studio | ORD-4001, $380, day 45 | `credit_offer_pending` (C2) |
| `over_limit` | Copperline | ORD-5001, $250, day 10 | held: `over_per_refund_limit` (C4) |
| `balance_below_full` | Juniper Labs | ORD-6001, $120 with $50 already refunded | held: `balance_below_full` (C5) |

## Stripe charges

No Stripe charges are created here. Every charge `_id` is `PLACEHOLDER_<order_id>`; Jason replaces these with real Stripe test charge IDs (and updates any references) during the event.

## Loading

```
python data/seed/load.py --dry-run   # print what would be written; no database
python data/seed/load.py             # needs MONGODB_URI_APP
```

Safe to run twice: documents are upserted, `paid_at` is recomputed from `days_ago` in New York time, and `refunded_cents` and today's `reserved_cents` are only set on first insert, so money state is never reset. The loader never writes `events`, `entitlements` or `cases`.
