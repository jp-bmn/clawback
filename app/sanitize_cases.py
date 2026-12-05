"""Remove private billing fields from legacy case snapshots before enabling the judge user.

Run after deploying the new writer: python -m app.sanitize_cases
"""
from app.db import get_client, get_db
from app.pipeline import storable_facts


def sanitize_cases(db):
    changed = 0
    for case in db.cases.find({}, {"facts.customer": 1, "facts.charge": 1}):
        facts = case.get("facts") or {}
        public = storable_facts(facts)
        fields = {
            f"facts.{kind}.{field}": ""
            for kind in ("customer", "charge")
            for field in (facts.get(kind) or {})
            if field not in public[kind]
        }
        if fields:
            changed += db.cases.update_one({"_id": case["_id"]}, {"$unset": fields}).modified_count
    return changed


if __name__ == "__main__":
    with get_client("app") as client:
        print(f"Sanitized {sanitize_cases(get_db(client))} case snapshots.")
