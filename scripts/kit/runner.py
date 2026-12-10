"""Sends approved actions that are due. Deterministic: no model is involved.

Guarantees:
  - an action is claimed inside one transaction, so two workers never process the same one;
  - the action id is the gateway idempotency key, so a repeat can never send twice;
  - conditions are checked again just before sending;
  - nothing is sent outside the sending window (days and hours in the user's time zone);
  - an unconfirmed send is recorded as contact and is never resent.
"""
import json
from datetime import datetime, timedelta, timezone

from . import identity, registry, settings
from .db import now_iso, transaction
from .gateway import GatewayUnavailable

LEASE_MINUTES = 10
# Refusals that are about timing or setup, not about this person: try again tomorrow.
DEFER = {"rate_limited", "insufficient_credits", "authentication_required"}


def _claim(db, worker, now):
    """Takes one due, approved action, or one whose earlier worker died mid-flight."""
    stamp = now_iso(now)
    lease = now_iso(now + timedelta(minutes=LEASE_MINUTES))
    with transaction(db):
        row = db.execute(
            "select * from actions where approved = 1 and due_at <= ? and "
            "(status = 'planned' or (status = 'claimed' and lease_until <= ?)) order by due_at, id limit 1",
            (stamp, stamp),
        ).fetchone()
        if not row:
            return None
        db.execute("update actions set status = 'claimed', claimed_by = ?, lease_until = ?, updated_at = ? where id = ?", (worker, lease, stamp, row["id"]))
        return dict(row)


def _finish(db, action, status, stamp, execution_id=None, charged=None, error=None, log_status=None, channel=None, stop=None, thread_ref=None):
    with transaction(db):
        db.execute(
            "update actions set status = ?, execution_id = ?, charged_micros = ?, error = ?, thread_ref = ?, lease_until = null, updated_at = ? where id = ?",
            (status, execution_id, charged, error, thread_ref, stamp, action["id"]),
        )
        if status == "sent" and channel == "linkedin":
            # The member ID we sent to is how the reply will name its sender.
            member = identity.normalize_linkedin(str(json.loads(action["args"]).get("user_id") or ""))
            if member:
                db.execute(
                    "insert or ignore into aliases (person_id, kind, value, verified, source) values (?, 'linkedin', ?, 1, 'send')",
                    (action["person_id"], member),
                )
        if log_status and execution_id:
            db.execute(
                "insert or ignore into contact_log (person_id, channel, at, status, execution_id, origin) values (?, ?, ?, ?, ?, 'local')",
                (action["person_id"], channel, stamp, log_status, execution_id),
            )
        if stop:
            db.execute(
                "update enrollments set state = 'stopped', stop_reason = ? where campaign_id = ? and person_id = ? and state = 'active'",
                (stop, action["campaign_id"], action["person_id"]),
            )


def run_due(db, gateway, worker, now=None, limit=50):
    """Processes up to `limit` due actions. Returns a count per outcome."""
    now = now or datetime.now(timezone.utc)
    summary = {"sent": 0, "failed": 0, "unknown": 0, "cancelled": 0, "retry_later": 0, "deferred": 0}
    if not settings.Window(settings.load(db)).is_open(now):
        # Whatever is due waits for the window to open again; nothing is lost.
        return dict(summary, outside_sending_window=True)
    for _ in range(limit):
        action = _claim(db, worker, now)
        if not action:
            break
        stamp = now_iso(now)
        channel = "email" if action["tool_id"].startswith("email") else "linkedin"

        # Conditions may have changed since planning: check again before sending.
        enrollment = db.execute(
            "select state from enrollments where campaign_id = ? and person_id = ?", (action["campaign_id"], action["person_id"])
        ).fetchone()
        suppressed = db.execute("select 1 from suppressed where person_id = ?", (action["person_id"],)).fetchone()
        if suppressed or not enrollment or enrollment["state"] != "active":
            _finish(db, action, "cancelled", stamp, error="suppressed" if suppressed else "enrollment_not_active")
            summary["cancelled"] += 1
            continue

        try:
            envelope = gateway.call("execute_tool", {
                "tool_id": action["tool_id"],
                "args": json.loads(action["args"]),
                "account_id": action["account_id"],
                "idempotency_key": action["id"],
            })
        except GatewayUnavailable:
            # Nothing is known. Leave it claimed: when the lease runs out it is
            # tried again with the same key, which cannot send twice.
            summary["retry_later"] += 1
            continue

        status = envelope.get("status")
        execution_id = envelope.get("execution_id")
        code = (envelope.get("error") or {}).get("code")
        if status == "completed":
            data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
            _finish(db, action, "sent", stamp, execution_id, (envelope.get("cost") or {}).get("charged_micros"), log_status="completed", channel=channel,
                    thread_ref=data.get("chat_id") or data.get("id"))
            summary["sent"] += 1
        elif status in ("unknown_outcome", "pending"):
            # It may have reached the person. Treat as contacted; never resend.
            _finish(db, action, "unknown", stamp, execution_id, error=code, log_status=status, channel=channel)
            summary["unknown"] += 1
        elif status in DEFER:
            with transaction(db):
                db.execute(
                    "update actions set status = 'planned', lease_until = null, error = ?, due_at = ?, updated_at = ? where id = ?",
                    (code or status, now_iso(now + timedelta(days=1)), stamp, action["id"]),
                )
            summary["deferred"] += 1
        else:
            if code == "recipient_suppressed":
                registry.suppress(db, action["person_id"], "gateway suppression")
            _finish(db, action, "failed", stamp, execution_id, error=code or status, stop=code or status)
            summary["failed"] += 1
    return summary
