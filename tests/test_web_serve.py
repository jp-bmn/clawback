"""web/serve.py: static UI, read-only judge proxy, demo threads. No database, no network."""
import httpx
import pytest
from fastapi.testclient import TestClient

from web.serve import create_app


def upstream(calls):
    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"ok": True})
    return httpx.MockTransport(handler)


@pytest.fixture
def judge():
    calls = []
    return TestClient(create_app("judge", "http://api", upstream(calls)), follow_redirects=False), calls


@pytest.fixture
def admin():
    calls = []
    return TestClient(create_app("admin", "http://api", upstream(calls)), follow_redirects=False), calls


def test_judge_serves_only_judge_assets(judge):
    client, calls = judge
    for path in ("/ui/judge/", "/ui/shared/dashboard.js", "/ui/shared/style.css"):
        assert client.get(path).status_code == 200, path
    assert client.get("/").headers["location"] == "/ui/judge/"
    for path in ("/ui/admin/", "/ui/portal/", "/ui/serve.py", "/ui/DESIGN_BRIEF.md"):
        assert client.get(path).status_code == 404, path
    assert calls == []


def test_private_proxy_serves_reviewer_and_portal_pages(admin):
    client, _ = admin
    for path in ("/ui/admin/", "/ui/portal/"):
        assert client.get(path).status_code == 200, path


def test_judge_forwards_only_read_routes(judge):
    client, calls = judge
    assert client.get("/queue").status_code == 200
    assert client.get("/receipts/abc").status_code == 200
    assert client.get("/budget/today").status_code == 200
    assert calls == [("GET", "/queue"), ("GET", "/receipts/abc"), ("GET", "/budget/today")]


@pytest.mark.parametrize("method,path", [
    ("POST", "/threads"), ("POST", "/cases/1/review"), ("POST", "/queue"), ("DELETE", "/queue"),
    ("GET", "/admin/queue"), ("GET", "/portal/customers"), ("GET", "/cases/1/review"),
])
def test_judge_refuses_everything_else(judge, method, path):
    client, calls = judge
    assert client.request(method, path).status_code in (404, 405)
    assert calls == []


def test_judge_has_no_demo_threads_route(judge):
    client, calls = judge
    assert client.get("/demo/threads").status_code == 404 and calls == []


def test_admin_forwards_writes(admin):
    client, calls = admin
    assert client.post("/threads", json={"thread_id": "t", "raw_text": "From: a@b.c"}).status_code == 200
    assert calls == [("POST", "/threads")]


def test_demo_threads_never_include_answer_keys(admin):
    client, _ = admin
    threads = client.get("/demo/threads").json()
    assert threads and all(set(t) == {"thread_id", "case", "raw_text"} for t in threads)
    assert all(t["raw_text"].startswith("From:") for t in threads)


def test_unreachable_api_is_a_502_with_detail():
    def boom(request):
        raise httpx.ConnectError("down")
    client = TestClient(create_app("judge", "http://api", httpx.MockTransport(boom)))
    r = client.get("/queue")
    assert r.status_code == 502 and "unreachable" in r.json()["detail"]


@pytest.mark.parametrize("mode,expected", [("admin", "demo-token"), ("judge", None)])
def test_only_the_private_proxy_supplies_server_configured_token(monkeypatch, mode, expected):
    monkeypatch.setenv("ADMIN_TOKEN", "demo-token")
    seen = []

    def handler(request):
        seen.append(request.headers.get("X-Admin-Token"))
        return httpx.Response(200, json={})

    client = TestClient(create_app(mode, "http://api", httpx.MockTransport(handler)))
    assert client.get("/budget/today", headers={"X-Admin-Token": "browser-value"}).status_code == 200
    assert seen == [expected]


def test_admin_proxy_adds_the_admin_token_header_not_the_browser():
    seen = []

    def handler(request: httpx.Request):
        seen.append(request.headers.get("x-admin-token"))
        return httpx.Response(200, json={})
    client = TestClient(create_app("admin", "http://api", httpx.MockTransport(handler), admin_token="s3cret"))
    client.get("/admin/queue", headers={"x-admin-token": "browser-supplied"})
    assert seen == ["s3cret"]  # the proxy's token wins; nothing from the page is trusted


def test_judge_proxy_never_sends_an_admin_token():
    seen = []

    def handler(request: httpx.Request):
        seen.append(request.headers.get("x-admin-token"))
        return httpx.Response(200, json={})
    client = TestClient(create_app("judge", "http://api", httpx.MockTransport(handler), admin_token="s3cret"))
    client.get("/queue")
    assert seen == [None]
