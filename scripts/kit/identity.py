"""Normalises the identifiers used to recognise a person.

These rules mirror the gateway's (src/core/recipients.ts) so a local match and
a gateway contact-history match agree.
"""
import re
import unicodedata
from urllib.parse import unquote

_MEMBER_ID = re.compile(r"^(AC[ow]AA[A-Za-z0-9_-]{8,}|\d+)$", re.IGNORECASE)


def normalize_email(value):
    return (value or "").strip().lower()


def normalize_linkedin(value):
    """A profile URL in one spelling, or a bare member ID kept as given."""
    trimmed = (value or "").strip()
    rest = re.sub(r"^https?://", "", trimmed, flags=re.IGNORECASE)
    rest = re.sub(r"^(?:[a-z0-9-]+\.)*linkedin\.com(?=/|$)", "linkedin.com", rest, flags=re.IGNORECASE)
    if not re.match(r"^linkedin\.com(/|$)", rest, flags=re.IGNORECASE):
        return trimmed
    rest = re.sub(r"[?#].*$", "", rest, flags=re.DOTALL).rstrip("/")
    if re.search(r"%[0-9a-fA-F]{2}", rest):
        rest = unquote(rest)
    rest = unicodedata.normalize("NFC", rest)
    match = re.match(r"^linkedin\.com/in/([^/]+)$", rest, flags=re.IGNORECASE)
    if match and _MEMBER_ID.match(match.group(1)):
        return match.group(1)
    return rest.lower()


def normalize(kind, value):
    return normalize_email(value) if kind == "email" else normalize_linkedin(value)


def name_key(name, company):
    """Same name at the same company: a reason to look twice, never a reason to merge."""
    def squash(text):
        text = unicodedata.normalize("NFKD", text or "")
        text = "".join(ch for ch in text if not unicodedata.combining(ch))
        return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()

    name, company = squash(name), squash(company)
    return f"{name}|{company}" if name and company else None
