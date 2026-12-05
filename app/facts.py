"""Facts: load merchant records for a claim. Owner: Jason.

See docs/PRD.md: Components (facts.py), Request lifecycle step 2, Authorization check 3.
Returns the facts dict documented in app/models.py. Domain lookup problems never raise:
registered_days_ago=None and lookup_ok=False.
"""
import re
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from app.models import DomainEvidence

NY = ZoneInfo("America/New_York")
_TOKEN = re.compile(r"[A-Za-z0-9_\-]*\d[A-Za-z0-9_\-]*")


def _tokens(ref: str | None) -> list[str]:
    return _TOKEN.findall(ref or "")


def _find_charge(db, ref: str | None):
    """Return the one unambiguous charge and whether multiple references conflicted."""
    if not ref:
        return None, False
    tokens = {token.casefold() for token in _tokens(ref)}
    candidates = tokens | {ref.strip().casefold()}
    alternatives = "|".join(re.escape(c) for c in candidates)
    exact = {"$regex": f"^(?:{alternatives})$", "$options": "i"}
    matches = list(db.charges.find({"$or": [{"order_id": exact}, {"_id": exact}]}).limit(2))
    if len(matches) > 1:
        return None, True
    charge = matches[0] if matches else None
    if len(tokens) > 1:
        # A charge ID and its merchant order ID may legitimately name one purchase.
        aliases = {str((charge or {}).get(key, "")).casefold() for key in ("order_id", "_id")}
        if not tokens <= aliases:
            return None, True
    return charge, False


def _as_utc(value) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _paid_ny_date(value) -> date:
    """New York calendar day of a payment. A date-only string (the seed loader writes
    "2026-11-23") already is a New York date; reading it as midnight UTC would put it on the
    previous New York day and age every charge by one day."""
    if isinstance(value, str) and len(value.strip()) == 10:
        return date.fromisoformat(value.strip())
    return _as_utc(value).astimezone(NY).date()


def levenshtein(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _default_lookup(db, domain: str, now: datetime) -> int | None:
    """Days since registration: `domain_fixtures` collection first, else live RDAP."""
    fixture = db.domain_fixtures.find_one({"_id": domain})
    if fixture is not None:
        return fixture.get("registered_days_ago")
    import httpx

    resp = httpx.get(f"https://rdap.org/domain/{domain}", timeout=3.0, follow_redirects=True)
    resp.raise_for_status()
    for event in resp.json().get("events", []):
        if event.get("eventAction") == "registration":
            registered = _as_utc(event["eventDate"])
            return max(0, (now - registered).days)
    return None


def _domain_evidence(db, sender_email: str, now: datetime, domain_lookup) -> dict:
    domain = sender_email.rsplit("@", 1)[-1].strip().lower()
    closest, best = None, None
    for cust in db.customers.find({}, {"known_domains": 1}):
        for known in cust.get("known_domains") or []:
            d = levenshtein(domain, known.lower())
            if d >= 1 and (best is None or d < best):
                closest, best = known, d
    days, ok = None, False
    try:
        lookup = domain_lookup or (lambda dom: _default_lookup(db, dom, now))
        value = lookup(domain)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            days, ok = int(value), True
    except Exception:
        pass
    return DomainEvidence(
        sender_domain=domain,
        closest_known_domain=closest,
        edit_distance=best,
        registered_days_ago=days,
        lookup_ok=ok,
    ).model_dump()


def load_facts(db, claim, now: datetime | None = None, domain_lookup=None) -> dict:
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(NY).date()

    charge, ambiguous = _find_charge(db, claim.order_ref)
    resolution = "ambiguous" if ambiguous else "direct"
    if not charge and not ambiguous:
        charge, ambiguous = _find_charge(db, claim.suggested_order_id)
        resolution = "suggested" if claim.suggested_order_id else "none"
        if ambiguous:
            resolution = "ambiguous"
    owner_id = charge["customer_id"] if charge else None

    # Requester: an account this sender / portal session is verified for.
    if claim.channel == "portal":
        accounts = list(db.customers.find({"_id": claim.customer_id})) if claim.customer_id else []
    elif claim.sender_email:
        email = re.escape(claim.sender_email.strip().lower())
        accounts = list(
            db.customers.find({"verified_requesters": {"$regex": f"^{email}$", "$options": "i"}})
        )
    else:
        accounts = []
    requester = next((a for a in accounts if a["_id"] == owner_id), accounts[0] if accounts else None)
    verified = requester is not None and (charge is None or owner_id == requester["_id"])

    if charge:
        customer = db.customers.find_one({"_id": owner_id})
    else:
        customer = requester

    days = None
    if charge and charge.get("paid_at"):
        days = (today - _paid_ny_date(charge["paid_at"])).days

    existing = db.entitlements.find_one({"charge_id": charge["_id"]}) if charge else None
    fingerprint = (customer or {}).get("card_fingerprint")
    intro = (
        db.entitlements.find_one({"_id": f"{fingerprint}:intro_guarantee"}) if fingerprint else None
    )

    evidence = None
    if not verified and claim.channel == "email" and claim.sender_email:
        evidence = _domain_evidence(db, claim.sender_email, now, domain_lookup)

    return {
        "today": today.isoformat(),
        "verified_requester": verified,
        "requester_customer_id": requester["_id"] if requester else None,
        "customer": customer,
        "charge": charge,
        "order_resolution": resolution,
        "days_since_payment": days,
        "existing_entitlement": existing,
        "intro_entitlement": intro,
        "domain_evidence": evidence,
    }
