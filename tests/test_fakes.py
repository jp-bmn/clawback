"""Checks that the shared fake behaves like Stripe, so other tests can trust it."""
import pytest


def test_same_key_returns_same_refund(fake_stripe):
    a = fake_stripe.create(charge="ch_1", amount=4500, idempotency_key="ch_1:full")
    b = fake_stripe.create(charge="ch_1", amount=4500, idempotency_key="ch_1:full")
    assert a.id == b.id and len(fake_stripe.refunds) == 1 and len(fake_stripe.calls) == 2


def test_lost_reply_then_retry_recovers_original(fake_stripe):
    fake_stripe.script("connection_error", "succeeded")
    with pytest.raises(fake_stripe.APIConnectionError):
        fake_stripe.create(charge="ch_1", amount=4500, idempotency_key="ch_1:full")
    r = fake_stripe.create(charge="ch_1", amount=4500, idempotency_key="ch_1:full")
    assert r.status == "succeeded" and len(fake_stripe.refunds) == 1


def test_scripted_status(fake_stripe):
    fake_stripe.script("requires_action")
    assert fake_stripe.create(charge="ch_2", amount=100, idempotency_key="k").status == "requires_action"


def test_rejects_float_amount(fake_stripe):
    with pytest.raises(TypeError):
        fake_stripe.create(charge="ch_3", amount=45.5, idempotency_key="k3")


def test_patches_real_stripe_module(fake_stripe):
    stripe = pytest.importorskip("stripe")
    r = stripe.Refund.create(charge="ch_9", amount=4500, idempotency_key="ch_9:full")
    assert r.id in {x.id for x in fake_stripe.refunds.values()}
    assert fake_stripe.calls[-1]["idempotency_key"] == "ch_9:full"
