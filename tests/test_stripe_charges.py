"""stripe_charges: plan, test-key guard, idempotent re-run and output shape. No network."""
import json
import os
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest

from app import stripe_charges as sc

SEED = Path(__file__).resolve().parent.parent / "data" / "seed"
SECRET = "sk_test_FAKEKEYFORTESTSONLY0123456789"


class FakeStripe:
    """Stands in for the stripe module; honors idempotency keys; fingerprint per token."""

    def __init__(self, charge_as_id=False, fp_on_pm_only=False):
        self.calls = []
        self.by_key = {}
        self.charge_as_id = charge_as_id
        self.fp_on_pm_only = fp_on_pm_only
        self.refund_status = "succeeded"
        self.charges = {}
        self.PaymentIntent = self.Charge = self.Refund = self.PaymentMethod = self

    @staticmethod
    def fp(token):
        return "fp_" + token.removeprefix("pm_card_")

    def _once(self, kind, key, build):
        self.calls.append((kind, key))
        return self.by_key.setdefault((kind, key), build())

    def create(self, **kw):
        key = kw["idempotency_key"]
        if "charge" in kw:  # Refund.create
            return self._once("refund", key, lambda: {"id": f"re_{len(self.by_key)}", "status": self.refund_status, **kw})
        n = len(self.by_key)
        token = kw["payment_method"]
        charge = {"id": f"ch_{n}", "payment_method": f"pm_{n}", "token": token}
        if not self.fp_on_pm_only:
            charge["payment_method_details"] = {"card": {"fingerprint": self.fp(token)}}

        def build():
            self.charges[charge["id"]] = charge
            return {
                "id": f"pi_{n}", "status": "succeeded", "amount": kw["amount"],
                "latest_charge": charge["id"] if self.charge_as_id else charge,
            }

        return self._once("pi", key, build)

    def retrieve(self, id_):  # Charge.retrieve / PaymentMethod.retrieve
        self.calls.append(("retrieve", id_))
        if id_.startswith("re_"):
            return {"id": id_, "status": self.refund_status}
        if id_.startswith("ch_"):
            return self.charges[id_]
        token = next(c["token"] for c in self.charges.values() if c["payment_method"] == id_)
        return {"card": {"fingerprint": self.fp(token)}}

    def writes(self):
        return [c for c in self.calls if c[0] in ("pi", "refund")]


def seed():
    return (json.loads((SEED / "charges.json").read_text()),
            json.loads((SEED / "customers.json").read_text()))


def mini():
    customers = [{"_id": "a"}, {"_id": "b"}]
    charges = [
        {"_id": "PLACEHOLDER_k1", "order_id": "k1", "customer_id": "a", "amount_cents": 12000, "refunded_cents": 5000, "disputed": False},
        {"_id": "PLACEHOLDER_k2", "order_id": "k2", "customer_id": "b", "amount_cents": 4000, "refunded_cents": 0, "disputed": True},
        {"_id": "PLACEHOLDER_k3", "order_id": "k3", "customer_id": "b", "amount_cents": 900, "refunded_cents": 0, "disputed": False},
    ]
    return charges, customers


@pytest.fixture(autouse=True)
def _no_real_key(monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)


# ---------------------------------------------------------------- planning


def test_plan_shapes_amounts_tokens_and_keys():
    charges, customers = mini()
    plan = sc.plan_charges(charges, customers)
    assert [(s["kind"], s["key"]) for s in plan] == [
        ("charge", "k1"), ("prior_refund", "k1"), ("charge", "k2"), ("charge", "k3")]
    by = {(s["kind"], s["key"]): s for s in plan}
    assert all(type(s["amount_cents"]) is int for s in plan)
    assert by["charge", "k1"]["idempotency_key"] == "clawback-seed:k1"
    assert by["prior_refund", "k1"]["idempotency_key"] == "clawback-seed-prior:k1"
    assert by["prior_refund", "k1"]["amount_cents"] == 5000
    assert by["charge", "k2"]["payment_method"] == sc.DISPUTE_TOKEN
    assert by["charge", "k3"]["payment_method"] != sc.DISPUTE_TOKEN
    assert by["charge", "k1"]["payment_method"] != by["charge", "k3"]["payment_method"]
    assert plan == sc.plan_charges(charges, customers)  # deterministic


def test_one_token_per_customer_and_dispute_does_not_set_customer_card():
    charges, customers = mini()
    plan = sc.plan_charges(charges, customers)
    assert sc.customer_tokens(plan)["b"] == "pm_card_mastercard"  # k3, not the dispute card


def test_disputed_only_customer_uses_dispute_token():
    plan = sc.plan_charges(mini()[0][1:2], [{"_id": "b"}])
    assert sc.customer_tokens(plan) == {"b": sc.DISPUTE_TOKEN}


def test_seed_plan_covers_every_charge_without_accidental_sharing():
    charges, customers = seed()
    plan = sc.plan_charges(charges, customers)
    steps = [s for s in plan if s["kind"] == "charge"]
    assert [s["key"] for s in steps] == [c["order_id"] for c in charges]
    assert len({s["idempotency_key"] for s in plan}) == len(plan)
    for c, s in zip(charges, steps):
        assert s["amount_cents"] == c["amount_cents"]
        assert (s["payment_method"] == sc.DISPUTE_TOKEN) == c["disputed"]
    priors = {s["key"]: s["amount_cents"] for s in plan if s["kind"] == "prior_refund"}
    assert priors == {c["order_id"]: c["refunded_cents"] for c in charges if c["refunded_cents"] > 0}
    assert priors  # the seed has a partly refunded charge
    assert sc.shared_groups(sc.customer_tokens(plan)) == {}
    assert set(sc.customer_tokens(plan)) == {c["customer_id"] for c in charges}


def test_shared_card_warning_and_override():
    charges, customers = mini()
    plan = sc.plan_charges(charges, customers, {"b": "pm_card_visa"})
    tokens = sc.customer_tokens(plan)
    assert tokens == {"a": "pm_card_visa", "b": "pm_card_visa"}
    warns = sc.warnings_for(tokens, "payment method token", overridden={"b"})
    assert len(warns) == 1 and "WARNING" in warns[0]
    assert "a, b" in warns[0] and "--cards override" in warns[0]


def test_more_customers_than_tokens_warns():
    customers = [{"_id": f"c{i}"} for i in range(len(sc.DEFAULT_TOKENS) + 1)]
    charges = [{"order_id": c["_id"], "customer_id": c["_id"], "amount_cents": 1000,
                "refunded_cents": 0, "disputed": False} for c in customers]
    tokens = sc.customer_tokens(sc.plan_charges(charges, customers))
    assert list(sc.shared_groups(tokens).values()) == [["c0", f"c{len(sc.DEFAULT_TOKENS)}"]]


@pytest.mark.parametrize("cards", [{"zzz": "pm_card_visa"}, {"a": "tok_visa"}, {"a": sc.DISPUTE_TOKEN}])
def test_bad_overrides_rejected(cards):
    charges, customers = mini()
    with pytest.raises(sc.PlanError):
        sc.plan_charges(charges, customers, cards)


@pytest.mark.parametrize("patch", [{"amount_cents": 10.5}, {"amount_cents": 0}, {"amount_cents": True},
                                    {"refunded_cents": 20000}, {"order_id": "k2"}])
def test_bad_amounts_rejected(patch):
    charges, customers = mini()
    charges[0].update(patch)
    with pytest.raises(sc.PlanError):
        sc.plan_charges(charges, customers)


# ------------------------------------------------------------- execution


def test_execute_calls_stripe_with_expected_shapes():
    charges, customers = mini()
    fake = FakeStripe()
    sc.execute_plan(fake, sc.plan_charges(charges, customers))
    assert [c[1] for c in fake.writes()] == [
        "clawback-seed:k1", "clawback-seed-prior:k1", "clawback-seed:k2", "clawback-seed:k3"]
    pi = next(v for (k, key), v in fake.by_key.items() if key == "clawback-seed:k1")
    assert pi["amount"] == 12000
    refund = fake.by_key["refund", "clawback-seed-prior:k1"]
    assert refund["amount"] == 5000 and refund["charge"] == pi["latest_charge"]["id"]


def test_pi_kwargs_exact():
    seen = []

    class Spy(FakeStripe):
        def create(self, **kw):
            seen.append(kw)
            return super().create(**kw)

    charges, customers = mini()
    spy = Spy()
    sc.execute_plan(spy, sc.plan_charges(charges[:1], customers))
    pi_kw = seen[0]
    assert pi_kw["currency"] == "usd" and pi_kw["confirm"] is True
    assert pi_kw["automatic_payment_methods"] == {"enabled": True, "allow_redirects": "never"}
    assert type(pi_kw["amount"]) is int and pi_kw["payment_method"] == "pm_card_visa"
    assert "latest_charge" in pi_kw["expand"]


def test_output_shape_and_customer_fingerprint():
    charges, customers = mini()
    out = sc.execute_plan(FakeStripe(), sc.plan_charges(charges, customers))
    assert set(out) == {"charges", "customers"}
    assert set(out["charges"]) == {"k1", "k2", "k3"}
    for v in out["charges"].values():
        assert set(v) == {"stripe_charge_id", "card_fingerprint"} and v["stripe_charge_id"].startswith("ch_")
    assert out["charges"]["k2"]["card_fingerprint"] == "fp_createDispute"
    assert out["customers"] == {"a": {"card_fingerprint": "fp_visa"},
                                "b": {"card_fingerprint": "fp_mastercard"}}


@pytest.mark.parametrize("kw", [{"charge_as_id": True}, {"fp_on_pm_only": True}])
def test_unexpanded_charge_and_fingerprint_fallback(kw):
    charges, customers = mini()
    out = sc.execute_plan(FakeStripe(**kw), sc.plan_charges(charges, customers))
    assert out["charges"]["k1"]["card_fingerprint"] == "fp_visa"


def test_rerun_returns_identical_output_and_objects():
    charges, customers = mini()
    plan = sc.plan_charges(charges, customers)
    fake = FakeStripe()
    first = sc.execute_plan(fake, plan)
    objects = dict(fake.by_key)
    assert sc.execute_plan(fake, plan) == first
    assert fake.by_key == objects  # nothing new created


def test_non_succeeded_payment_intent_fails():
    fake = FakeStripe()
    orig = fake.create
    fake.create = lambda **kw: {**orig(**kw), "status": "requires_action"}
    with pytest.raises(RuntimeError, match="requires_action"):
        sc.execute_plan(fake, sc.plan_charges(*mini()[:1], mini()[1]))


# ------------------------------------------------------------------- CLI


def write_inputs(tmp_path, cards=None):
    charges, customers = mini()
    paths = {"charges": tmp_path / "ch.json", "customers": tmp_path / "cu.json", "out": tmp_path / "out.json"}
    paths["charges"].write_text(json.dumps(charges))
    paths["customers"].write_text(json.dumps(customers))
    argv = [f"--{k}={v}" for k, v in paths.items()]
    if cards:
        (tmp_path / "cards.json").write_text(json.dumps(cards))
        argv.append(f"--cards={tmp_path / 'cards.json'}")
    return argv, paths["out"]


@pytest.mark.parametrize("key", ["sk_live_abc123", "rk_live_abc123", "pk_test_abc", "garbage", ""])
def test_non_test_key_refused_with_zero_calls(tmp_path, monkeypatch, capsys, key):
    argv, out = write_inputs(tmp_path)
    monkeypatch.setenv("STRIPE_SECRET_KEY", key)
    fake = FakeStripe()
    assert sc.main(argv, client=fake) == 2
    assert fake.calls == [] and not out.exists()
    assert not key or key not in capsys.readouterr().err


def test_live_key_refused_loudly_and_default_client_refuses(monkeypatch, capsys):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_abc123")
    with pytest.raises(sc.KeyRefused, match="LIVE"):
        sc._default_stripe()
    monkeypatch.delenv("STRIPE_SECRET_KEY")
    with pytest.raises(sc.KeyRefused):
        sc._default_stripe()


def test_missing_key_refused(tmp_path):
    argv, out = write_inputs(tmp_path)
    fake = FakeStripe()
    assert sc.main(argv, client=fake) == 2 and fake.calls == []


def test_dry_run_needs_no_key_and_makes_no_calls(tmp_path, capsys):
    argv, out = write_inputs(tmp_path)
    fake = FakeStripe()
    assert sc.main(argv + ["--dry-run"], client=fake) == 0
    text = capsys.readouterr().out
    assert fake.calls == [] and not out.exists()
    assert "k1" in text and sc.DISPUTE_TOKEN in text and "prior refund" in text


def test_dry_run_with_live_key_still_no_calls(tmp_path, monkeypatch):
    argv, _ = write_inputs(tmp_path)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_abc123")
    fake = FakeStripe()
    assert sc.main(argv + ["--dry-run"], client=fake) == 0 and fake.calls == []


def test_main_writes_output_without_secret_and_rerun_is_identical(tmp_path, monkeypatch, capsys):
    argv, out = write_inputs(tmp_path, cards={"b": "pm_card_visa"})
    monkeypatch.setenv("STRIPE_SECRET_KEY", SECRET)
    fake = FakeStripe()
    assert sc.main(argv, client=fake) == 0
    first = out.read_text()
    shown = capsys.readouterr().out
    doc = json.loads(first)
    assert set(doc) == {"charges", "customers"}
    assert doc["customers"]["a"] == doc["customers"]["b"]  # deliberate shared card
    assert "WARNING" in shown and "paste each stripe_charge_id" in shown
    assert "--apply-seed" in shown and "data/seed/load.py" in shown
    assert SECRET not in first and SECRET not in shown and "sk_test_" not in first

    assert sc.main(argv, client=fake) == 0
    assert out.read_text() == first
    assert len({v["id"] for k, v in fake.by_key.items() if k[0] == "pi"}) == 3


def test_main_reports_stripe_failure_without_writing(tmp_path, monkeypatch, capsys):
    argv, out = write_inputs(tmp_path)
    monkeypatch.setenv("STRIPE_SECRET_KEY", SECRET)

    class Boom(FakeStripe):
        def create(self, **kw):
            raise RuntimeError("boom")

    assert sc.main(argv, client=Boom()) == 1
    assert not out.exists() and SECRET not in capsys.readouterr().err


def test_bad_cards_file_exits_2(tmp_path):
    argv, _ = write_inputs(tmp_path, cards={"nobody": "pm_card_visa"})
    fake = FakeStripe()
    assert sc.main(argv + ["--dry-run"], client=fake) == 2 and fake.calls == []


# ------------------------------------------------- order_id identification


def test_seed_key_wins_over_order_id_and_order_id_is_the_default():
    assert sc.charge_key({"seed_key": "s", "order_id": "ORD-1"}) == "s"
    assert sc.charge_key({"order_id": "ORD-1"}) == "ORD-1"
    ch = {"order_id": "ORD-1", "customer_id": "a", "amount_cents": 1000, "refunded_cents": 500}
    plan = sc.plan_charges([ch, {**ch, "order_id": "ORD-2", "seed_key": "s2"}], [{"_id": "a"}])
    assert [s["idempotency_key"] for s in plan] == [
        "clawback-seed:ORD-1", "clawback-seed-prior:ORD-1", "clawback-seed:s2", "clawback-seed-prior:s2"]


def test_real_seed_idempotency_keys_use_order_id():
    charges, customers = seed()
    keys = {s["idempotency_key"] for s in sc.plan_charges(charges, customers)}
    assert "clawback-seed:ORD-6001" in keys and "clawback-seed-prior:ORD-6001" in keys
    assert not any("PLACEHOLDER" in k for k in keys)


# ------------------------------------------------------------ --apply-seed


def write_seed(tmp_path, charges=None, customers=None):
    c, u = mini()
    cp, up = tmp_path / "charges.json", tmp_path / "customers.json"
    cp.write_text(json.dumps(charges or c, indent=2) + "\n")
    up.write_text(json.dumps(customers or u, indent=2) + "\n")
    return cp, up


IDS = {
    "charges": {"k1": {"stripe_charge_id": "ch_1", "card_fingerprint": "fp_a"},
                "k2": {"stripe_charge_id": "ch_2", "card_fingerprint": "fp_b"},
                "k3": {"stripe_charge_id": "ch_3", "card_fingerprint": "fp_b"}},
    "customers": {"a": {"card_fingerprint": "fp_a"}, "b": {"card_fingerprint": "fp_b"}},
}


def test_apply_seed_replaces_ids_adds_fingerprints_and_keeps_the_rest(tmp_path):
    cp, up = write_seed(tmp_path)
    before_c, before_u = json.loads(cp.read_text()), json.loads(up.read_text())
    changes = sc.apply_seed(IDS, cp, up)
    assert len(changes) == 5
    after_c, after_u = json.loads(cp.read_text()), json.loads(up.read_text())
    assert [c["_id"] for c in after_c] == ["ch_1", "ch_2", "ch_3"]
    for old, new in zip(before_c, after_c):
        assert list(old) == list(new) and {**old, "_id": new["_id"]} == new  # order and rest intact
    assert after_u == [{**u, "card_fingerprint": IDS["customers"][u["_id"]]["card_fingerprint"]} for u in before_u]
    for p in (cp, up):
        text = p.read_text()
        assert text.endswith("}\n") or text.endswith("]\n")
        assert json.dumps(json.loads(text), indent=2) + "\n" == text


def test_apply_seed_twice_changes_nothing(tmp_path):
    cp, up = write_seed(tmp_path)
    sc.apply_seed(IDS, cp, up)
    snap = (cp.read_bytes(), up.read_bytes())
    assert sc.apply_seed(IDS, cp, up) == []
    assert (cp.read_bytes(), up.read_bytes()) == snap


def test_apply_seed_refuses_other_real_id_without_force_and_writes_nothing(tmp_path):
    cp, up = write_seed(tmp_path)
    sc.apply_seed(IDS, cp, up)
    snap = (cp.read_bytes(), up.read_bytes())
    other = {"charges": {"k1": {"stripe_charge_id": "ch_NEW", "card_fingerprint": "fp_a"}}, "customers": {}}
    with pytest.raises(sc.SeedError, match="--force"):
        sc.apply_seed(other, cp, up)
    assert (cp.read_bytes(), up.read_bytes()) == snap
    sc.apply_seed(other, cp, up, force=True)
    assert json.loads(cp.read_text())[0]["_id"] == "ch_NEW"


def test_apply_seed_refuses_other_fingerprint_without_force(tmp_path):
    cp, up = write_seed(tmp_path)
    sc.apply_seed(IDS, cp, up)
    other = {"charges": {}, "customers": {"a": {"card_fingerprint": "fp_other"}}}
    with pytest.raises(sc.SeedError, match="card_fingerprint"):
        sc.apply_seed(other, cp, up)
    sc.apply_seed(other, cp, up, force=True)
    assert json.loads(up.read_text())[0]["card_fingerprint"] == "fp_other"


def test_apply_seed_partial_ids_touch_only_what_we_have(tmp_path):
    cp, up = write_seed(tmp_path)
    part = {"charges": {"k1": IDS["charges"]["k1"]}, "customers": {"a": IDS["customers"]["a"]}}
    sc.apply_seed(part, cp, up)
    assert [c["_id"] for c in json.loads(cp.read_text())] == ["ch_1", "PLACEHOLDER_k2", "PLACEHOLDER_k3"]
    assert "card_fingerprint" not in json.loads(up.read_text())[1]


def test_apply_seed_unknown_charge_or_noncanonical_file_refused(tmp_path):
    cp, up = write_seed(tmp_path)
    bad = {"charges": {"nope": IDS["charges"]["k1"]}, "customers": {}}
    with pytest.raises(sc.SeedError, match="not in"):
        sc.apply_seed(bad, cp, up)
    cp.write_text(json.dumps(json.loads(cp.read_text())))  # compact JSON: a rewrite would reformat it
    with pytest.raises(sc.SeedError, match="not rewriting"):
        sc.apply_seed(IDS, cp, up)


# ----------------------------------------- --apply-seed on a copy of the real seed


def copy_real_seed(tmp_path):
    import shutil

    dest = tmp_path / "seed"
    shutil.copytree(SEED, dest)
    return dest


def load_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("seed_load", SEED / "load.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_apply(seed_dir, fake, *extra, out=None, check_db=False):
    args = [f"--charges={seed_dir / 'charges.json'}", f"--customers={seed_dir / 'customers.json'}",
            f"--out={out or seed_dir.parent / 'ids.json'}", "--apply-seed", *extra]
    with nullcontext() if check_db else patch.object(sc, "check_target"):
        return sc.main(args, client=fake)


def test_apply_seed_on_real_seed_copy_still_passes_the_loader(tmp_path, monkeypatch):
    seed_dir = copy_real_seed(tmp_path)
    orig_charges = json.loads((seed_dir / "charges.json").read_text())
    monkeypatch.setenv("STRIPE_SECRET_KEY", SECRET)
    fake = FakeStripe()
    assert run_apply(seed_dir, fake) == 0

    charges = json.loads((seed_dir / "charges.json").read_text())
    customers = json.loads((seed_dir / "customers.json").read_text())
    assert [c["order_id"] for c in charges] == [c["order_id"] for c in orig_charges]
    assert all(c["_id"].startswith("ch_") for c in charges)
    assert len({c["_id"] for c in charges}) == len(charges)
    assert all(c["card_fingerprint"].startswith("fp_") for c in customers)
    for old, new in zip(orig_charges, charges):
        assert list(old) == list(new) and {**old, "_id": new["_id"]} == new

    load = load_module()
    errors = load.validate(
        load.read("merchant.json"), load.read("policy_v1.json"), customers, charges,
        load.read_threads(), load.read("domain_fixtures.json"))
    assert errors == []
    monkeypatch.setattr(load, "SEED_DIR", seed_dir)
    monkeypatch.setattr(sys, "argv", ["load.py", "--dry-run"])
    assert load.main() == 0
    docs = load.build(load.read("merchant.json"), load.read("policy_v1.json"),
                      load.read("customers.json"), load.read("charges.json"),
                      load.read_threads(), load.read("domain_fixtures.json"))
    assert {d["_id"] for d in docs["charges"]} == {c["_id"] for c in charges}


def test_apply_seed_rerun_is_a_noop_and_leaves_original_seed_untouched(tmp_path, monkeypatch):
    before = {p.name: p.read_bytes() for p in SEED.glob("*.json")}
    seed_dir = copy_real_seed(tmp_path)
    monkeypatch.setenv("STRIPE_SECRET_KEY", SECRET)
    fake = FakeStripe()
    assert run_apply(seed_dir, fake) == 0
    snap = {p.name: p.read_bytes() for p in seed_dir.glob("*.json")}
    ids1 = (tmp_path / "ids.json").read_text()
    assert run_apply(seed_dir, fake) == 0  # charges.json now has real ids; plan still keyed by order_id
    assert {p.name: p.read_bytes() for p in seed_dir.glob("*.json")} == snap
    assert (tmp_path / "ids.json").read_text() == ids1
    assert {p.name: p.read_bytes() for p in SEED.glob("*.json")} == before


def test_without_apply_seed_seed_files_are_not_touched(tmp_path, monkeypatch):
    seed_dir = copy_real_seed(tmp_path)
    before = {p.name: p.read_bytes() for p in seed_dir.glob("*.json")}
    monkeypatch.setenv("STRIPE_SECRET_KEY", SECRET)
    argv = [f"--charges={seed_dir / 'charges.json'}", f"--customers={seed_dir / 'customers.json'}",
            f"--out={tmp_path / 'ids.json'}"]
    assert sc.main(argv, client=FakeStripe()) == 0
    assert {p.name: p.read_bytes() for p in seed_dir.glob("*.json")} == before


@pytest.mark.parametrize("extra", [["--apply-seed", "--dry-run"], ["--force"]])
def test_apply_seed_with_dry_run_or_force_alone_is_a_usage_error(tmp_path, extra):
    seed_dir = copy_real_seed(tmp_path)
    fake = FakeStripe()
    argv = [f"--charges={seed_dir / 'charges.json'}", f"--customers={seed_dir / 'customers.json'}", *extra]
    with pytest.raises(SystemExit) as e:
        sc.main(argv, client=fake)
    assert e.value.code == 2 and fake.calls == []


def test_apply_seed_conflict_after_run_exits_1_and_keeps_out_file(tmp_path, monkeypatch, capsys):
    seed_dir = copy_real_seed(tmp_path)
    cp = seed_dir / "charges.json"
    charges = json.loads(cp.read_text())
    charges[0]["_id"] = "ch_hand_edited"
    cp.write_text(json.dumps(charges, indent=2) + "\n")
    snap = cp.read_bytes(), (seed_dir / "customers.json").read_bytes()
    monkeypatch.setenv("STRIPE_SECRET_KEY", SECRET)
    assert run_apply(seed_dir, FakeStripe()) == 1
    assert (tmp_path / "ids.json").exists()  # the ids are never lost
    assert (cp.read_bytes(), (seed_dir / "customers.json").read_bytes()) == snap
    assert "--force" in capsys.readouterr().err
    assert run_apply(seed_dir, FakeStripe(), "--force") == 0
    assert json.loads(cp.read_text())[0]["_id"] != "ch_hand_edited"


def test_apply_seed_noncanonical_file_fails_before_any_stripe_call(tmp_path, monkeypatch):
    seed_dir = copy_real_seed(tmp_path)
    cp = seed_dir / "charges.json"
    cp.write_text(json.dumps(json.loads(cp.read_text())))
    monkeypatch.setenv("STRIPE_SECRET_KEY", SECRET)
    fake = FakeStripe()
    assert run_apply(seed_dir, fake) == 2 and fake.calls == []


def test_apply_seed_not_applied_when_stripe_fails(tmp_path, monkeypatch):
    seed_dir = copy_real_seed(tmp_path)
    before = {p.name: p.read_bytes() for p in seed_dir.glob("*.json")}
    monkeypatch.setenv("STRIPE_SECRET_KEY", SECRET)

    class Boom(FakeStripe):
        def create(self, **kw):
            raise RuntimeError("boom")

    assert run_apply(seed_dir, Boom()) == 1
    assert {p.name: p.read_bytes() for p in seed_dir.glob("*.json")} == before


def test_apply_seed_with_live_key_refused_and_seed_untouched(tmp_path, monkeypatch):
    seed_dir = copy_real_seed(tmp_path)
    before = {p.name: p.read_bytes() for p in seed_dir.glob("*.json")}
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_abc123")
    fake = FakeStripe()
    assert run_apply(seed_dir, fake) == 2 and fake.calls == []
    assert {p.name: p.read_bytes() for p in seed_dir.glob("*.json")} == before

@pytest.mark.parametrize("status", ["failed", "pending", "requires_action", None])
def test_unsuccessful_prior_refund_keeps_fixture_files(tmp_path, monkeypatch, status):
    seed_dir = copy_real_seed(tmp_path)
    charges = seed_dir / "charges.json"
    original = charges.read_bytes()
    fake = FakeStripe()
    fake.refund_status = status
    monkeypatch.setenv("STRIPE_SECRET_KEY", SECRET)
    assert run_apply(seed_dir, fake) == 1
    assert charges.read_bytes() == original
    assert not (tmp_path / "ids.json").exists()


def test_preseeded_workspace_preserves_charge_and_ledger(db, tmp_path, monkeypatch):
    from conftest import TEST_URI
    from data.seed import load

    seed_dir = copy_real_seed(tmp_path)
    monkeypatch.setenv("STRIPE_SECRET_KEY", SECRET)
    monkeypatch.setenv("MONGODB_URI_APP", TEST_URI)
    monkeypatch.setenv("MONGODB_DB", db.name)
    charges = seed_dir / "charges.json"
    original = charges.read_bytes()
    docs = load.build(*(load.read(name) for name in ("merchant.json", "policy_v1.json", "customers.json",
                                                     "charges.json")), load.read_threads(), load.read("domain_fixtures.json"))
    load.write(db, docs)
    charge = docs["charges"][0]
    db.events.insert_one({"charge_id": charge["_id"], "type": "reserved"})
    fake = FakeStripe()
    assert run_apply(seed_dir, fake, "--force", check_db=True) == 1
    assert fake.calls == [] and charges.read_bytes() == original
    charge["_id"] = "ch_opaque"
    with pytest.raises(load.ChargeIdentityConflict):
        load.write(db, docs)
    saved = list(db.charges.find({"order_id": charge["order_id"]}))
    assert len(saved) == 1 and saved[0]["_id"] == db.events.find_one({"type": "reserved"})["charge_id"]


def test_reload_provisioned_seed_keeps_one_charge_per_order(db, tmp_path, monkeypatch):
    from conftest import TEST_URI
    from data.seed import load

    seed_dir = copy_real_seed(tmp_path)
    monkeypatch.setenv("STRIPE_SECRET_KEY", SECRET)
    monkeypatch.setenv("MONGODB_URI_APP", TEST_URI)
    monkeypatch.setenv("MONGODB_DB", db.name)
    monkeypatch.setattr(load, "SEED_DIR", seed_dir)
    monkeypatch.setattr(sys, "argv", ["load.py"])
    fake = FakeStripe()
    for _ in range(2):
        assert run_apply(seed_dir, fake, check_db=True) == 0
        assert load.main() == 0
    actual = {c["order_id"]: c["_id"] for c in db.charges.find()}
    expected = {c["order_id"]: c["_id"] for c in load.read("charges.json")}
    assert actual == expected and db.charges.count_documents({}) == len(expected)
    assert all(charge.startswith("ch_") for charge in actual.values())
