# File owners

One owner per file. Nobody edits another owner's file. Only Jason edits `app/main.py`.

| Path | Owner |
| --- | --- |
| `app/models.py` | Jason (changes reviewed with Joel) |
| `app/facts.py`, `app/rules.py`, `app/ledger.py`, `app/execute.py`, `app/reconcile.py`, `app/main.py` | Jason |
| `app/intake.py`, `app/memory.py`, `app/receipts.py`, `web/` | Joel |
| `data/seed/` | Joel, with a Coder Agent |
| `tests/` | Coder Agent, reviewed by Jason (Joel's intake tests reviewed by Joel) |
| `README.md` | Coder Agent, reviewed by Joel |
| `docs/PRD.md`, `scripts/` | Joel |

**Coder Agents may write only in `tests/`, `data/seed/` and `README.md`.**
