"""The persistent prospect registry: imports, matching and classification.

Matching is deliberately conservative:
  - a verified email or a LinkedIn identifier that we already hold is the same person;
  - an unverified email match, a name-and-company match, or identifiers that point
    at two different people go to review and are never merged automatically;
  - provider-specific IDs are never compared across providers.
"""
import json

from . import identity
from .db import new_id, now_iso, transaction

NEW = "new"
EXISTING = "existing_never_contacted"
CONTACTED = "previously_contacted"
ACTIVE = "active"
SUPPRESSED = "suppressed"
AMBIGUOUS = "ambiguous"


def _aliases_of(record):
    found = []
    if record.get("linkedin"):
        found.append(("linkedin", identity.normalize_linkedin(record["linkedin"]), 1))
    if record.get("email"):
        found.append(("email", identity.normalize_email(record["email"]), 1 if record.get("email_verified") else 0))
    return [alias for alias in found if alias[1]]


def classify_person(db, person_id):
    """Where a known person stands across every campaign."""
    if db.execute("select 1 from suppressed where person_id = ?", (person_id,)).fetchone():
        return SUPPRESSED
    if db.execute("select 1 from enrollments where person_id = ? and state = 'active'", (person_id,)).fetchone():
        return ACTIVE
    if db.execute("select 1 from contact_log where person_id = ?", (person_id,)).fetchone():
        return CONTACTED
    if db.execute("select 1 from actions where person_id = ? and status in ('sent','unknown','claimed')", (person_id,)).fetchone():
        return CONTACTED
    return EXISTING


def _match(db, record, aliases):
    """Returns ('match', person_id) | ('new', None) | ('ambiguous', reason, candidates)."""
    strong, weak = set(), set()
    for kind, value, verified in aliases:
        row = db.execute("select person_id, verified from aliases where kind = ? and value = ?", (kind, value)).fetchone()
        if not row:
            continue
        # Both sides must vouch for an email; a LinkedIn identifier is its own proof.
        (strong if kind == "linkedin" or (verified and row["verified"]) else weak).add(row["person_id"])

    if len(strong) > 1 or (strong and weak - strong):
        return ("ambiguous", "identifiers point at different people", sorted(strong | weak))
    if strong:
        return ("match", next(iter(strong)))
    if weak:
        return ("ambiguous", "matched only on an unverified email", sorted(weak))

    key = identity.name_key(record.get("name"), record.get("company"))
    if key:
        same = [row["id"] for row in db.execute("select id, display_name, company from persons") if identity.name_key(row["display_name"], row["company"]) == key]
        if same:
            return ("ambiguous", "same name and company as an existing person", sorted(same))
    return ("new", None, None)


def import_list(db, name, source, records, now=None):
    """Imports one list. Returns counts per classification; changes nothing silently.

    Each record: {provider_id, name, company, linkedin?, email?, email_verified?}.
    Re-importing a list with the same name adds to it.
    """
    stamp = now_iso(now)
    counts = {NEW: 0, EXISTING: 0, CONTACTED: 0, ACTIVE: 0, SUPPRESSED: 0, AMBIGUOUS: 0, "skipped_no_identifier": 0}
    with transaction(db):
        row = db.execute("select id from lists where name = ?", (name,)).fetchone()
        list_id = row["id"] if row else new_id()
        if not row:
            db.execute("insert into lists (id, name, source, imported_at) values (?, ?, ?, ?)", (list_id, name, source, stamp))

        for record in records:
            aliases = _aliases_of(record)
            if not aliases:
                counts["skipped_no_identifier"] += 1
                continue
            outcome = _match(db, record, aliases)
            if outcome[0] == "ambiguous":
                db.execute(
                    "insert into reviews (list_id, record, candidates, reason) values (?, ?, ?, ?)",
                    (list_id, json.dumps(record, sort_keys=True), json.dumps(outcome[2]), outcome[1]),
                )
                counts[AMBIGUOUS] += 1
                continue

            if outcome[0] == "match":
                person_id = outcome[1]
                classification = classify_person(db, person_id)
            else:
                person_id = new_id()
                db.execute(
                    "insert into persons (id, display_name, company, created_at) values (?, ?, ?, ?)",
                    (person_id, record.get("name"), record.get("company"), stamp),
                )
                classification = NEW

            for kind, value, verified in aliases:
                db.execute(
                    "insert into aliases (person_id, kind, value, verified, source) values (?, ?, ?, ?, ?) "
                    "on conflict (kind, value) do update set verified = max(verified, excluded.verified)",
                    (person_id, kind, value, verified, source),
                )
            if record.get("provider_id"):
                db.execute(
                    "insert or ignore into sightings (person_id, provider, provider_id, list_id, seen_at) values (?, ?, ?, ?, ?)",
                    (person_id, source, str(record["provider_id"]), list_id, stamp),
                )
            already = db.execute("select 1 from list_members where list_id = ? and person_id = ?", (list_id, person_id)).fetchone()
            if not already:
                db.execute("insert into list_members (list_id, person_id, classification) values (?, ?, ?)", (list_id, person_id, classification))
                counts[classification] += 1
    return {"list_id": list_id, "counts": counts}


def suppress(db, person_id, reason, now=None):
    """Stops everything for this person, in every campaign."""
    with transaction(db):
        db.execute("insert or ignore into suppressed (person_id, reason, at) values (?, ?, ?)", (person_id, reason, now_iso(now)))
        db.execute("update enrollments set state = 'stopped', stop_reason = ? where person_id = ? and state = 'active'", (reason, person_id))
        db.execute("update actions set status = 'cancelled', updated_at = ? where person_id = ? and status = 'planned'", (now_iso(now), person_id))


def aliases_for(db, person_id):
    return [dict(row) for row in db.execute("select kind, value, verified from aliases where person_id = ?", (person_id,))]


def open_reviews(db):
    return [dict(row) for row in db.execute("select id, list_id, record, candidates, reason from reviews where resolved = 0")]
