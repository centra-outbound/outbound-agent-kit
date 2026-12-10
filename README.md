# Outbound agent kit

Scripts an AI agent runs on its own machine to do supervised outbound through the gateway: one prospect registry across every list and campaign, no double contact, planned sends across connected accounts, replies that stop a campaign, and meeting availability.

- Python 3.10 or later, standard library only. State lives in one SQLite file.
- `SKILL.md` is the entry point for an agent: rules, default limits and the workflow. `references/workflow.md` shows enrollment.
- `skills/outbound-copywriting/` is a second skill: how to write the messages, by type of message, with a guide for writing to French prospects.
- Tests: `python3 -m unittest discover -s tests`

## Install

Clone this repository into the folder your agent runtime loads skills from, then set three environment variables in the runtime's secret store: `GATEWAY_URL` (the gateway's address), `GATEWAY_API_KEY` (a scoped key created in the gateway console) and `OUTBOUND_DB` (a path on storage that survives restarts). Nothing else to install.

## Status

Tested against a stand-in for the gateway (`tests/`). It has not yet run a supervised campaign on a live agent runtime; treat the first one as a trial, with a small list and a person watching.

## Versions

- **0.3.1**: the agent asks which LinkedIn account and mailboxes send a campaign; a sequence is shown to the user as a table followed by the full messages; `drafts --campaign NAME` lists what is planned.
- **0.3.0**: default sending window and daily limits, kept in `settings` and enforced by the scripts (a limit per kind of action, sends spread over the day, nothing sent outside the window); follow-up gaps counted in working days; the copywriting skill. The user's time zone must be set before anything is planned. No schema change.
- **0.2.0**: follow-up steps (`campaigns.plan_followups`), online-meeting links and event updates in the booking workflow. Database schema version 2; a version 1 database is upgraded in place the first time it is opened.
- **0.1.0**: registry, enrollment, approval, sending, reconciliation, replies, availability.

Changing `assets/schema.sql` means adding the matching statements to `MIGRATIONS` in `scripts/kit/db.py` and raising `SCHEMA_VERSION`.

## Licence

MIT. See `LICENSE`.
