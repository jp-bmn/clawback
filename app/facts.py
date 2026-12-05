"""Facts: load merchant records for a claim. Owner: Jason.

See docs/PRD.md: Components (facts.py), Request lifecycle step 2, Authorization check 3.
Returns the facts dict described in app/receipts.py: verified_requester, customer, charge,
existing_entitlement, and DomainEvidence for an unverified sender (lookup_ok=False on failure).
"""


def load_facts(db, claim):
    raise NotImplementedError("Jason: see docs/PRD.md, Components")
