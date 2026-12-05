"""Load only the .env settings a process needs. Exported values take precedence."""
import os
from pathlib import Path

from dotenv import dotenv_values

PRIVATE_API_SETTINGS = (
    "MONGODB_URI_APP", "MONGODB_DB", "ADMIN_TOKEN", "ADMIN_AUTH_REQUIRED", "STRIPE_SECRET_KEY",
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_MODEL", "COGNEE_ENABLED", "COGNEE_TIMEOUT_S",
    "COGNEE_WRITE_TIMEOUT_S", "LLM_PROVIDER", "LLM_MODEL", "LLM_API_KEY", "LLM_ENDPOINT",
    "EMBEDDING_PROVIDER", "EMBEDDING_MODEL", "EMBEDDING_API_KEY", "EMBEDDING_ENDPOINT",
    "EMBEDDING_DIMENSIONS",
)


def load_settings(*names):
    values = dotenv_values(Path.cwd() / ".env")
    for name in names:
        if values.get(name) is not None:
            os.environ.setdefault(name, values[name])
