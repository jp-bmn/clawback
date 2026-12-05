"""Admin-token auth on the private API (Jason). The judge app and the customer portal stay open."""
import pytest
from fastapi.testclient import TestClient

from app.main import Deps, create_app
from pipeline_fixtures import claim, env, run  # noqa: F401

TOKEN = "s3cret-admin-token"
BODIES = {
    "post /threads": ("post", "/threads", {"thread_id": "t", "raw_text": "refund 1042"}),
    "get /admin/results": ("get", "/admin/results", None),
    "get /admin/queue": ("get", "/admin/queue", None),
    "get /admin/receipts": ("get", "/admin/receipts/{cid}", None),
    "get /budget/today": ("get", "/budget/today", None),
    "post reconcile": ("post", "/cases/{cid}/reconcile", None),
    "post review": ("post", "/cases/{cid}/review", {"action": "deny", "reviewer": "r", "reason": "no"}),
    "post feedback": ("post", "/cases/{cid}/feedback", {"reviewer": "r", "text": "note"}),
}


def api_for(env, token=TOKEN, required=False, llm=None):
    return TestClient(create_app(Deps("app", env.client, env.db, env.stripe, llm,
                                      admin_token=token, admin_auth_required=required)))


def call(api, spec, cid, headers=None):
    method, path, body = spec
    return getattr(api, method)(path.format(cid=cid), headers=headers or {}, **({"json": body} if body else {}))


@pytest.mark.parametrize("name", BODIES)
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"X-Admin-Token": "nope"},
                                     {"Authorization": "Basic " + TOKEN}, {"Authorization": "Bearer "}])
def test_private_routes_reject_missing_or_wrong_token(env, name, headers):
    held = run(env, claim("1044"))
    r = call(api_for(env), BODIES[name], held["_id"], headers)
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("headers", [{"Authorization": f"Bearer {TOKEN}"}, {"Authorization": f"bearer {TOKEN}"},
                                     {"X-Admin-Token": TOKEN}])
def test_either_header_form_is_accepted(env, headers):
    held = run(env, claim("1044"))
    api = api_for(env)
    assert call(api, BODIES["get /admin/queue"], held["_id"], headers).status_code == 200
    assert call(api, BODIES["get /admin/receipts"], held["_id"], headers).status_code == 200
    assert call(api, BODIES["get /budget/today"], held["_id"], headers).status_code == 200
    assert call(api, BODIES["post feedback"], held["_id"], headers).status_code == 200


def test_auth_is_checked_before_the_case_lookup(env):
    api = api_for(env)
    assert api.get("/admin/receipts/does-not-exist").status_code == 401
    assert api.get("/admin/receipts/does-not-exist", headers={"X-Admin-Token": TOKEN}).status_code == 404


def test_rejected_thread_never_reaches_the_llm_or_the_pipeline(env):
    calls = []
    api = api_for(env, llm=lambda p: calls.append(p) or "{}")
    assert api.post("/threads", json={"thread_id": "t", "raw_text": "refund"}).status_code == 401
    assert calls == [] and env.db.cases.count_documents({}) == 0 and env.stripe.creates == []


def test_rejected_review_writes_nothing(env):
    held = run(env, claim("1044"))
    before, sent = env.db.events.count_documents({}), len(env.stripe.creates)
    api = api_for(env)
    r = api.post(f"/cases/{held['_id']}/review", json={"action": "approve", "reviewer": "x", "reason": "y"})
    assert r.status_code == 401 and env.db.events.count_documents({}) == before and len(env.stripe.creates) == sent
    ok = api.post(f"/cases/{held['_id']}/review", headers={"X-Admin-Token": TOKEN},
                  json={"action": "deny", "reviewer": "x", "reason": "y"})
    assert ok.status_code == 200 and env.db.events.count_documents({}) > before


def test_health_and_portal_stay_open_and_health_reports_auth(env):
    api = api_for(env)
    assert api.get("/health").json() == {"ok": True, "admin_auth": True}
    assert api.get("/portal/customers").status_code == 200
    assert api.get("/portal/customers/cus_acme/orders").status_code == 200
    assert api.get("/portal/customers/cus_acme/requests").status_code == 200
    r = api.post("/portal/requests", json={"customer_id": "cus_acme", "order_id": "1042", "remedy": "refund"})
    assert r.status_code == 200 and r.json()["receipt"]["outcome"] == "refunded"


def test_no_token_configured_leaves_routes_open_for_local_dev(env):
    api = api_for(env, token="")
    assert api.get("/health").json() == {"ok": True, "admin_auth": False}
    assert api.get("/admin/queue").status_code == 200


def test_required_flag_fails_closed_when_the_token_is_missing(env):
    api = api_for(env, token="", required=True)
    for name, spec in BODIES.items():
        assert call(api, spec, "x", {"X-Admin-Token": ""}).status_code == 503, name
    assert api.get("/portal/customers").status_code == 200


def test_token_is_read_from_the_environment(env, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", TOKEN)
    monkeypatch.setenv("ADMIN_AUTH_REQUIRED", "1")
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe)))
    assert api.get("/admin/queue").status_code == 401
    assert api.get("/admin/queue", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
