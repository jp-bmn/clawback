"""Mongo fixtures for the money-safety and role tests: a throwaway database per test."""
import os
import uuid

import pytest
from pymongo import MongoClient

from app.db import ensure_budget_day, ensure_schema

TEST_URI = os.environ.get(
    "MONGODB_TEST_URI", "mongodb://dev:devpass@127.0.0.1:27017/?authSource=admin&replicaSet=rs0"
)


@pytest.fixture(scope="session")
def mongo_admin():
    client = MongoClient(TEST_URI, serverSelectionTimeoutMS=2000)
    try:
        client.admin.command("ping")
    except Exception as e:
        pytest.skip(f"test MongoDB unreachable ({type(e).__name__}); start it with ~/mongo/start.sh")
    yield client
    client.close()


@pytest.fixture
def db(mongo_admin):
    """Fresh database with schema, validators and budget day 2026-12-05 (cap $1,000)."""
    database = mongo_admin[f"cb_test_{uuid.uuid4().hex[:12]}"]
    ensure_schema(database)
    ensure_budget_day(database, "2026-12-05")
    yield database
    for cmd in ("dropAllUsersFromDatabase", "dropAllRolesFromDatabase"):
        database.command(cmd)
    mongo_admin.drop_database(database.name)
