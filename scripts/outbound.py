#!/usr/bin/env python3
"""Command line for the outbound agent kit. Every command prints JSON.

  outbound.py import   --list NAME --source PROVIDER --file records.json
  outbound.py reviews
  outbound.py suppress --person ID --reason TEXT
  outbound.py drafts   --campaign NAME     what is planned and not sent yet, to show the user
  outbound.py approve  --campaign NAME
  outbound.py run      [--worker ID]
  outbound.py reconcile
  outbound.py poll                      fetch new events; a reply stops that person's campaigns
  outbound.py replies                   replies not dealt with yet
  outbound.py handled --event ID
  outbound.py status
  outbound.py settings [--set KEY=VALUE ...]   sending window and daily limits; --set changes them

The database path comes from OUTBOUND_DB (default: ./outbound.db).
Enrollment and follow-ups need drafts written by the agent, so they are done
from Python: see references/workflow.md.
"""
import argparse
import json
import os
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from kit import campaigns, inbox, registry, runner, settings  # noqa: E402
from kit.db import connect  # noqa: E402
from kit.gateway import Gateway  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    load = commands.add_parser("import")
    load.add_argument("--list", required=True)
    load.add_argument("--source", required=True)
    load.add_argument("--file", required=True)
    commands.add_parser("reviews")
    block = commands.add_parser("suppress")
    block.add_argument("--person", required=True)
    block.add_argument("--reason", default="opt-out")
    show = commands.add_parser("drafts")
    show.add_argument("--campaign", required=True)
    ok = commands.add_parser("approve")
    ok.add_argument("--campaign", required=True)
    run = commands.add_parser("run")
    run.add_argument("--worker", default=f"{socket.gethostname()}-{os.getpid()}")
    commands.add_parser("reconcile")
    commands.add_parser("poll")
    commands.add_parser("replies")
    done = commands.add_parser("handled")
    done.add_argument("--event", required=True, type=int)
    commands.add_parser("status")
    prefs = commands.add_parser("settings")
    prefs.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    args = parser.parse_args(argv)

    db = connect(os.environ.get("OUTBOUND_DB", "outbound.db"))
    try:
        result = _dispatch(db, args)
    except settings.SettingsError as error:
        print(json.dumps({"error": str(error)}, indent=2))
        sys.exit(2)
    print(json.dumps(result, indent=2, sort_keys=True))


def _dispatch(db, args):
    if args.command == "import":
        result = registry.import_list(db, args.list, args.source, json.loads(Path(args.file).read_text()))
    elif args.command == "reviews":
        result = registry.open_reviews(db)
    elif args.command == "suppress":
        registry.suppress(db, args.person, args.reason)
        result = {"suppressed": args.person}
    elif args.command == "drafts":
        row = db.execute("select id from campaigns where name = ?", (args.campaign,)).fetchone()
        result = campaigns.drafts(db, row["id"]) if row else []
    elif args.command == "approve":
        row = db.execute("select id from campaigns where name = ?", (args.campaign,)).fetchone()
        result = {"approved": campaigns.approve(db, row["id"]) if row else 0}
    elif args.command == "run":
        result = runner.run_due(db, Gateway(), args.worker)
    elif args.command == "reconcile":
        result = campaigns.reconcile(db, Gateway())
    elif args.command == "poll":
        result = inbox.poll(db, Gateway())
    elif args.command == "replies":
        result = inbox.open_replies(db)
    elif args.command == "handled":
        inbox.mark_handled(db, args.event)
        result = {"handled": args.event}
    elif args.command == "settings":
        pairs = [pair.partition("=") for pair in args.set]
        if any(not separator for _, separator, _ in pairs):
            raise settings.SettingsError("--set takes KEY=VALUE")
        changes = {key.strip(): value for key, _, value in pairs}
        result = settings.change(db, changes) if changes else settings.load(db)
    else:
        result = {
            "persons": db.execute("select count(*) from persons").fetchone()[0],
            "open_reviews": db.execute("select count(*) from reviews where resolved = 0").fetchone()[0],
            "actions": {row["status"]: row["n"] for row in db.execute("select status, count(*) as n from actions group by status")},
            "open_replies": db.execute("select count(*) from replies where handled = 0").fetchone()[0],
            "awaiting_approval": db.execute("select count(*) from actions where status = 'planned' and approved = 0").fetchone()[0],
        }
    return result


if __name__ == "__main__":
    main()
