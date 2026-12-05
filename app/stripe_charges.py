"""Create the Stripe TEST charges behind the demo seed so a real refund can be demoed.

    python -m app.stripe_charges [--charges data/seed/charges.json]
        [--customers data/seed/customers.json] [--cards cards.json]
        [--out stripe_ids.json] [--dry-run | --apply-seed [--force]]

Reads the seed charges, creates one confirmed test PaymentIntent per charge (idempotency
key `clawback-seed:<order_id>`, so re-running returns the same objects), adds the prior
refund for charges the seed says were partly refunded (`clawback-seed-prior:<order_id>`),
and writes the resulting Stripe charge ids and card fingerprints to --out, keyed by
order_id. A charge is identified by its `seed_key` if it has one, else its `order_id`.

By default the seed files are not touched: paste the ids in by hand. --apply-seed does it
for you after a successful run: each charge `_id` (PLACEHOLDER_<order_id>) becomes the real
Stripe charge id and each customer gets `card_fingerprint`. It is idempotent and refuses to
replace a non-placeholder `_id` with a different id unless --force.

With --apply-seed, set MONGODB_URI_APP and MONGODB_DB to the intended target.
If placeholder charges are already loaded, use a fresh database for the Stripe demo.

TEST MODE ONLY: refuses to run unless STRIPE_SECRET_KEY starts with sk_test_ or rk_test_.
Stripe forgets idempotency keys after about 24 hours, so a re-run later than that creates
new test charges; keep the ids from the first run instead.
"""
import argparse
import json
import os
import sys

DISPUTE_TOKEN = "pm_card_createDispute"

# Stripe documented test payment methods, each with its own card fingerprint.
DEFAULT_TOKENS = (
    "pm_card_visa",
    "pm_card_mastercard",
    "pm_card_amex",
    "pm_card_discover",
    "pm_card_diners",
    "pm_card_jcb",
    "pm_card_unionpay",
    "pm_card_visa_debit",
    "pm_card_mastercard_debit",
    "pm_card_mastercard_prepaid",
)

TEST_PREFIXES = ("sk_test_", "rk_test_")
PLACEHOLDER_PREFIX = "PLACEHOLDER_"


class PlanError(ValueError):
    pass


class KeyRefused(Exception):
    pass


class SeedError(Exception):
    pass


def charge_key(ch):
    """How a seed charge is identified: its seed_key if it has one, else its order_id."""
    return ch.get("seed_key") or ch["order_id"]


# ---------------------------------------------------------------- planning (pure)


def plan_charges(charges, customers, card_overrides=None):
    """Seed charges + customers + {customer_id: pm token} -> ordered list of steps.

    Step kinds: "charge" (create and confirm a PaymentIntent) and "prior_refund" (refund
    `amount_cents` of the charge made by the preceding step with the same key).
    """
    overrides = dict(card_overrides or {})
    for cid, token in overrides.items():
        if not (isinstance(token, str) and token.startswith("pm_")):
            raise PlanError(f"--cards: {cid!r} must map to a pm_... token, got {token!r}")
        if token == DISPUTE_TOKEN:
            raise PlanError(f"--cards: {DISPUTE_TOKEN} is reserved for disputed seed charges")

    seen, charge_customers = set(), []
    for ch in charges:
        key = charge_key(ch)
        if key in seen:
            raise PlanError(f"duplicate charge key {key!r}")
        seen.add(key)
        amount, refunded = ch["amount_cents"], ch.get("refunded_cents", 0)
        if type(amount) is not int or amount <= 0:
            raise PlanError(f"{key}: amount_cents must be a positive integer, got {amount!r}")
        if type(refunded) is not int or not 0 <= refunded <= amount:
            raise PlanError(f"{key}: refunded_cents must be an integer in 0..amount_cents")
        if ch["customer_id"] not in charge_customers:
            charge_customers.append(ch["customer_id"])

    known = [c["_id"] for c in customers]
    unknown = sorted(set(overrides) - set(charge_customers))
    if unknown:
        raise PlanError(f"--cards: no seed charge for customer(s) {', '.join(unknown)}")

    ordered = [c for c in known if c in charge_customers]
    ordered += [c for c in charge_customers if c not in ordered]
    tokens = {
        cid: overrides.get(cid, DEFAULT_TOKENS[i % len(DEFAULT_TOKENS)])
        for i, cid in enumerate(ordered)
    }

    steps = []
    for ch in charges:
        key, disputed = charge_key(ch), bool(ch.get("disputed"))
        steps.append(
            {
                "kind": "charge",
                "key": key,
                "customer_id": ch["customer_id"],
                "amount_cents": ch["amount_cents"],
                "payment_method": DISPUTE_TOKEN if disputed else tokens[ch["customer_id"]],
                "disputed": disputed,
                "idempotency_key": f"clawback-seed:{key}",
            }
        )
        if ch.get("refunded_cents", 0) > 0:
            steps.append(
                {
                    "kind": "prior_refund",
                    "key": key,
                    "amount_cents": ch["refunded_cents"],
                    "idempotency_key": f"clawback-seed-prior:{key}",
                }
            )
    return steps


def customer_tokens(steps):
    """{customer_id: token} of each customer's card. A disputed charge (which must use the
    dispute token) only counts when the customer has no other charge."""
    charges = [s for s in steps if s["kind"] == "charge"]
    out = {s["customer_id"]: s["payment_method"] for s in charges if s["disputed"]}
    out.update({s["customer_id"]: s["payment_method"] for s in charges if not s["disputed"]})
    return out


def shared_groups(by_customer):
    """{value: [customer_id, ...]} for values (token or fingerprint) used by 2+ customers."""
    groups = {}
    for cid, value in by_customer.items():
        groups.setdefault(value, []).append(cid)
    return {v: c for v, c in groups.items() if len(c) > 1}


def warnings_for(by_customer, what, overridden=()):
    out = []
    for value, cids in shared_groups(by_customer).items():
        cids = sorted(cids)
        note = " (--cards override)" if any(c in overridden for c in cids) else ""
        out.append(f"WARNING: customers share the same {what} {value}: {', '.join(cids)}{note}")
    return out


# ------------------------------------------------------------ execution (stripe)


def require_test_key(key):
    """Raise KeyRefused unless `key` is a Stripe test-mode secret or restricted key."""
    if not key:
        raise KeyRefused("STRIPE_SECRET_KEY is not set")
    if key.startswith(("sk_live_", "rk_live_")):
        raise KeyRefused("REFUSING: STRIPE_SECRET_KEY is a LIVE key. This tool is test mode only.")
    if not key.startswith(TEST_PREFIXES):
        raise KeyRefused("REFUSING: STRIPE_SECRET_KEY must start with sk_test_ or rk_test_.")


def _default_stripe():
    import stripe

    key = os.environ.get("STRIPE_SECRET_KEY")
    require_test_key(key)
    stripe.api_key = key
    return stripe


def _get(obj, name):
    try:
        return obj[name]
    except (KeyError, TypeError, IndexError, AttributeError):
        return getattr(obj, name, None)


def _fingerprint(client, charge):
    details = _get(charge, "payment_method_details")
    card = _get(details, "card") if details is not None else None
    fp = _get(card, "fingerprint") if card is not None else None
    if fp:
        return fp
    pm_id = _get(charge, "payment_method")
    if pm_id:
        pm = client.PaymentMethod.retrieve(pm_id)
        fp = _get(_get(pm, "card"), "fingerprint")
    if not fp:
        raise RuntimeError(f"no card fingerprint found on charge {_get(charge, 'id')}")
    return fp


def execute_plan(client, plan):
    """Run the plan against Stripe. Returns the stripe_ids document (no secrets in it).

    "charges" is keyed by order_id (or seed_key), "customers" by customer_id.
    """
    client = client or _default_stripe()
    charges, customers = {}, {}
    ctoken = customer_tokens(plan)
    for step in plan:
        key = step["key"]
        if step["kind"] == "charge":
            pi = client.PaymentIntent.create(
                amount=step["amount_cents"],
                currency="usd",
                automatic_payment_methods={"enabled": True, "allow_redirects": "never"},
                payment_method=step["payment_method"],
                confirm=True,
                expand=["latest_charge"],
                metadata={"clawback_seed_key": key},
                idempotency_key=step["idempotency_key"],
            )
            status = _get(pi, "status")
            if status != "succeeded":
                raise RuntimeError(f"{key}: PaymentIntent status {status!r}, expected 'succeeded'")
            charge = _get(pi, "latest_charge")
            if isinstance(charge, str):
                charge = client.Charge.retrieve(charge)
            if charge is None:
                raise RuntimeError(f"{key}: PaymentIntent has no latest_charge")
            fp = _fingerprint(client, charge)
            charges[key] = {"stripe_charge_id": _get(charge, "id"), "card_fingerprint": fp}
            if ctoken.get(step["customer_id"]) == step["payment_method"]:
                customers[step["customer_id"]] = {"card_fingerprint": fp}
        else:
            refund = client.Refund.create(
                charge=charges[key]["stripe_charge_id"],
                amount=step["amount_cents"],
                metadata={"clawback_seed_key": key},
                idempotency_key=step["idempotency_key"],
            )
            status = _get(refund, "status")
            if status == "pending":
                refund = client.Refund.retrieve(_get(refund, "id"))
                status = _get(refund, "status")
            if status != "succeeded":
                raise RuntimeError(f"{key}: prior refund status {status!r}, expected 'succeeded'")
    return {"charges": charges, "customers": customers}


# ------------------------------------------------------------------ --apply-seed


def _read_canonical(path):
    """Parse a seed file we may rewrite; refuse unless a rewrite would change only our edits."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    data = json.loads(text)
    if json.dumps(data, indent=2, ensure_ascii=False) + "\n" != text:
        raise SeedError(f"{path} is not 2-space JSON with a trailing newline; not rewriting it")
    return data


def _write_atomic(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def apply_seed(ids, charges_path, customers_path, force=False):
    """Write the real charge ids and card fingerprints into the seed files.

    Replaces `_id` of each charge (matched by order_id / seed_key) and sets `card_fingerprint`
    on each customer we have one for; everything else is left as it was. Nothing is written
    unless every change is allowed. Returns a list of human-readable changes (empty on a
    repeat run).
    """
    charges, customers = _read_canonical(charges_path), _read_canonical(customers_path)
    by_key = {charge_key(c): c for c in charges}
    by_id = {c["_id"]: c for c in customers}
    changes = []
    for key, v in ids["charges"].items():
        if key not in by_key:
            raise SeedError(f"charge {key} is not in {charges_path}")
        ch, new = by_key[key], v["stripe_charge_id"]
        if ch["_id"] == new:
            continue
        if not ch["_id"].startswith(PLACEHOLDER_PREFIX) and not force:
            raise SeedError(
                f"charge {key} already has _id {ch['_id']}, not replacing it with {new} (use --force)"
            )
        changes.append(f"charges.json {key}: _id {ch['_id']} -> {new}")
        ch["_id"] = new
    for cid, v in ids["customers"].items():
        if cid not in by_id:
            raise SeedError(f"customer {cid} is not in {customers_path}")
        cust, new = by_id[cid], v["card_fingerprint"]
        old = cust.get("card_fingerprint")
        if old == new:
            continue
        if old and not force:
            raise SeedError(f"customer {cid} already has card_fingerprint {old}, not replacing it (use --force)")
        changes.append(f"customers.json {cid}: card_fingerprint {old or '(none)'} -> {new}")
        cust["card_fingerprint"] = new
    if changes:
        _write_atomic(charges_path, charges)
        _write_atomic(customers_path, customers)
    return changes


# ------------------------------------------------------------------------- CLI


def _load(path):
    with open(path) as f:
        return json.load(f)


def _money(cents):
    return f"${cents / 100:,.2f}"


def _print_plan(plan):
    print(f"{'order_id':<28}{'customer':<16}{'amount':>10}  {'payment method':<28}notes")
    for s in plan:
        if s["kind"] == "charge":
            note = "disputed" if s["disputed"] else ""
            print(
                f"{s['key']:<28}{s['customer_id']:<16}{_money(s['amount_cents']):>10}"
                f"  {s['payment_method']:<28}{note}"
            )
        else:
            print(f"{'  prior refund':<44}{_money(s['amount_cents']):>10}  {s['idempotency_key']}")


def _print_result(ids):
    print(f"{'order_id':<28}{'stripe_charge_id':<32}card_fingerprint")
    for key, v in ids["charges"].items():
        print(f"{key:<28}{v['stripe_charge_id']:<32}{v['card_fingerprint']}")


NEXT_STEPS = (
    "Next steps: paste each stripe_charge_id into data/seed/charges.json as that charge's _id "
    "(replacing PLACEHOLDER_<order_id>) and each card_fingerprint into customers.json as "
    "card_fingerprint (or re-run with --apply-seed to do both), then run python data/seed/load.py."
)


def check_target(expected_by_order):
    from app.db import get_client, get_db
    from data.seed.load import check_charge_ids

    with get_client("app") as mongo:
        check_charge_ids(get_db(mongo), expected_by_order)


def main(argv=None, client=None):
    from app.settings import load_settings
    load_settings("STRIPE_SECRET_KEY", "MONGODB_URI_APP", "MONGODB_DB")
    ap = argparse.ArgumentParser(prog="python -m app.stripe_charges", description=__doc__.split("\n")[0])
    ap.add_argument("--charges", default="data/seed/charges.json")
    ap.add_argument("--customers", default="data/seed/customers.json")
    ap.add_argument("--cards", help='JSON {"cust_id": "pm_card_..."} overriding the default cards')
    ap.add_argument("--out", default="stripe_ids.json")
    ap.add_argument("--dry-run", action="store_true", help="print the plan; no key, no Stripe call")
    ap.add_argument(
        "--apply-seed",
        action="store_true",
        help="after a successful run, write the ids into --charges (_id) and --customers (card_fingerprint)",
    )
    ap.add_argument("--force", action="store_true", help="with --apply-seed: replace non-placeholder values")
    args = ap.parse_args(argv)
    if args.apply_seed and args.dry_run:
        ap.error("--apply-seed cannot be combined with --dry-run")
    if args.force and not args.apply_seed:
        ap.error("--force only makes sense with --apply-seed")

    try:
        overrides = _load(args.cards) if args.cards else {}
        plan = plan_charges(_load(args.charges), _load(args.customers), overrides)
        if args.apply_seed:  # fail before any Stripe call if we could not rewrite the files
            charges = _read_canonical(args.charges)
            _read_canonical(args.customers)
    except (PlanError, SeedError, OSError, ValueError, KeyError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    warns = warnings_for(
        customer_tokens(plan), "payment method token", overridden=set(overrides)
    )

    if args.dry_run:
        print("DRY RUN: no Stripe calls will be made.")
        _print_plan(plan)
        for w in warns:
            print(w)
        return 0

    try:
        require_test_key(os.environ.get("STRIPE_SECRET_KEY"))
    except KeyRefused as e:
        print(str(e), file=sys.stderr)
        return 2

    if args.apply_seed:
        try:
            check_target({c["order_id"]: None if c["_id"].startswith(PLACEHOLDER_PREFIX) else c["_id"]
                          for c in charges})
        except Exception as exc:
            print(f"error: cannot apply seed to target database ({type(exc).__name__}). "
                  "Check MONGODB_URI_APP and use a fresh MONGODB_DB for changed charge IDs.", file=sys.stderr)
            return 1

    for w in warns:
        print(w)
    try:
        ids = execute_plan(client, plan)
    except Exception as e:  # Stripe errors and unexpected states: nothing is half-written
        print(f"error: Stripe step failed ({type(e).__name__}): {e}", file=sys.stderr)
        print("Re-run: idempotency keys make already-created objects return unchanged.", file=sys.stderr)
        return 1

    for w in warnings_for({c: v["card_fingerprint"] for c, v in ids["customers"].items()}, "card fingerprint"):
        print(w)
    with open(args.out, "w") as f:
        json.dump(ids, f, indent=2)
        f.write("\n")
    _print_result(ids)
    print(f"Wrote {args.out} (do not commit it).")
    if not args.apply_seed:
        print(NEXT_STEPS)
        return 0
    try:
        check_target({c["order_id"]: ids["charges"][charge_key(c)]["stripe_charge_id"] for c in charges})
    except Exception as exc:
        print(f"error: target database check failed ({type(exc).__name__}); seed files unchanged.", file=sys.stderr)
        return 1
    try:
        changes = apply_seed(ids, args.charges, args.customers, force=args.force)
    except SeedError as e:
        print(f"error: seed files not changed: {e}", file=sys.stderr)
        return 1
    for c in changes:
        print(f"  {c}")
    print(f"Seed files updated ({len(changes)} change(s))." if changes else "Seed files already up to date.")
    print("Next: python data/seed/load.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
