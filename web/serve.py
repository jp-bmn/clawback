"""Static server + API proxy for the web UI. Owner: Joel.

The pages call the API on their own origin ("/queue", "/admin/queue", ...). This server
serves web/ at /ui and forwards those paths to the real API, so the browser needs no CORS.
If app/main.py mounts web/ at /ui itself, this file is not needed.

    python -m web.serve --mode judge   # port 8090 -> http://127.0.0.1:8080 (judge API), GET only
    python -m web.serve --mode admin   # port 8001 -> http://127.0.0.1:8000 (private API)

admin mode adds the `X-Admin-Token` header from the ADMIN_TOKEN environment variable to every
request it forwards, so the browser never holds the token. The API (feat/admin-token-auth)
answers 401 without it.

judge mode is read-only: only GET on /queue, /receipts/*, /budget/today and /health is
forwarded; everything else is refused here, and the API's read-only database user would
refuse the write anyway. admin mode is private: never share its port.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.settings import load_settings

ROOT = Path(__file__).resolve().parent
THREADS_DIR = ROOT.parent / "data" / "seed" / "threads"

JUDGE_GET_PATHS = ("/queue", "/receipts/", "/budget/today", "/health")
DEFAULTS = {"judge": ("http://127.0.0.1:8080", 8090), "admin": ("http://127.0.0.1:8000", 8001)}


def _judge_allowed(method: str, path: str) -> bool:
    return method == "GET" and any(path == p or path.startswith(p) for p in JUDGE_GET_PATHS)


def create_app(mode: str, upstream: str | None = None, transport: httpx.AsyncBaseTransport | None = None,
               admin_token: str | None = None) -> FastAPI:
    if mode not in DEFAULTS:
        raise ValueError("mode must be 'judge' or 'admin'")
    base = (upstream or DEFAULTS[mode][0]).rstrip("/")
    if mode == "admin" and admin_token is None:
        load_settings("ADMIN_TOKEN")
        admin_token = os.environ.get("ADMIN_TOKEN", "")
    admin_token = admin_token.strip() if mode == "admin" else ""
    app = FastAPI(title=f"Clawback web ({mode})")
    directories = ("judge", "shared") if mode == "judge" else ("admin", "portal", "judge", "shared")
    for directory in directories:
        app.mount(f"/ui/{directory}", StaticFiles(directory=ROOT / directory, html=True), name=directory)

    @app.get("/", include_in_schema=False)
    def home():
        return RedirectResponse(f"/ui/{mode}/")

    if mode == "admin":
        @app.get("/demo/threads")
        def demo_threads():
            """Seeded demo threads (thread_id, case, raw_text). Never expected.json."""
            out = []
            for p in sorted(THREADS_DIR.glob("*.json")):
                t = json.loads(p.read_text(encoding="utf-8"))
                out.append({k: t[k] for k in ("thread_id", "case", "raw_text")})
            return out

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
    async def proxy(path: str, request: Request):
        full = "/" + path
        if mode == "judge" and not _judge_allowed(request.method, full):
            return Response("read-only judge view", status_code=405 if request.method != "GET" else 404)
        headers = {"X-Admin-Token": admin_token} if admin_token else {}
        if request.headers.get("content-type"):
            headers["content-type"] = request.headers["content-type"]
        async with httpx.AsyncClient(timeout=60, transport=transport) as client:
            try:
                r = await client.request(request.method, base + full, params=request.query_params,
                                         content=await request.body(), headers=headers)
            except httpx.HTTPError as e:
                return Response(json.dumps({"detail": f"API unreachable at {base}: {type(e).__name__}"}),
                                status_code=502, media_type="application/json")
        return Response(r.content, status_code=r.status_code,
                        media_type=r.headers.get("content-type", "application/json"))

    return app


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=sorted(DEFAULTS), required=True)
    ap.add_argument("--upstream")
    ap.add_argument("--port", type=int)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    import uvicorn
    uvicorn.run(create_app(a.mode, a.upstream), host=a.host, port=a.port or DEFAULTS[a.mode][1])


if __name__ == "__main__":
    main()
