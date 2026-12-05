"""FastAPI routes. Owner: Jason (only Jason edits this file).

Private API on port 8000; the redacted judge view on 8080 is a separate process.
See docs/PRD.md, "API".
"""
from fastapi import FastAPI

app = FastAPI(title="Clawback")


@app.get("/health")
def health():
    return {"ok": True}
