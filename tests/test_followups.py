"""Tests for follow-up steps and the schema upgrade. python3 -m unittest discover -s tests"""
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from kit import campaigns, inbox, registry, runner, settings  # noqa: E402
from kit.db import SCHEMA_VERSION, connect  # noqa: E402

MONDAY = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
ACCOUNTS = [{"id": "acct-a", "daily_capacity": 50, "eligible": True}]


class Gateway:
    """Stands in for the gateway: answers history checks, records sends, serves events."""

    def __init__(self):
        self.calls = []
        self.events = []
        self.outcome = "completed"

    def call(self, tool, payload=None):
        payload = payload or {}
        if tool == "check_contact_history":
            return {"status": "completed", "data": {"results": [
                {"identifier": v, "channel": "linkedin", "suppressed": False, "contacts": []} for v in payload.get("linkedin", [])
            ] + [{"identifier": v, "channel": "email", "suppressed": False, "contacts": []} for v in payload.get("emails", [])]}}
        if tool == "get_events":
            page = [e for e in self.events if e["id"] > payload.get("after", 0)]
            return {"status": "completed", "data": {"events": page, "next_cursor": page[-1]["id"] if page else payload.get("after", 0)}}
        if tool == "execute_tool":
            self.calls.append(payload)
            number = len(self.calls)
            if self.outcome != "completed":
                return {"status": self.outcome, "execution_id": f"exec-{number}", "error": {"code": "provider_timeout"}}
            if payload["tool_id"].startswith("email."):
                data = {"id": f"em-{number}"}
            else:
                chat = payload["args"].get("chat_id") or f"chat-{payload['args'].get('user_id', number)}"
                data = {"chat_id": chat, "message_id": f"msg-{number}"}
            return {"status": "completed", "execution_id": f"exec-{number}", "cost": {"charged_micros": 60000}, "data": data}
        raise AssertionError(tool)


def people(count):
    return [{"provider_id": f"a-{i}", "name": f"Recruteur {i}", "company": f"Cabinet {i}", "linkedin": f"linkedin.com/in/recruteur-{i}",
             "email": f"r{i}@cabinet{i}.fr", "email_verified": True} for i in range(1, count + 1)]


def followup(person, previous):
    return {"text": f"Relance {previous['step'] + 1} pour {person['display_name']}"}


class FollowupTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.folder.name) / "outbound.db")
        settings.change(self.db, {"timezone": "UTC"})
        self.gateway = Gateway()

    def tearDown(self):
        self.db.close()
        self.folder.cleanup()

    def started(self, channel="linkedin", count=2):
        """A campaign whose first message has been sent to everyone, on Monday at 10:00."""
        imported = registry.import_list(self.db, "liste", "a", people(count), now=MONDAY)
        campaign_id = campaigns.create_campaign(self.db, "campagne", channel, now=MONDAY)

        def first(person, alias):
            if channel == "email":
                return {"to": [alias["value"]], "subject": "Bonjour", "text": "Premier message"}
            return {"user_id": "ACoAA" + person["display_name"][-1], "text": "Premier message"}

        campaigns.enroll(self.db, campaign_id, imported["list_id"], ACCOUNTS, first, gateway=self.gateway, now=MONDAY)
        campaigns.approve(self.db, campaign_id, now=MONDAY)
        runner.run_due(self.db, self.gateway, "w1", now=MONDAY + timedelta(hours=2))
        return campaign_id

    def plan(self, campaign_id, days_later=0, **options):
        return campaigns.plan_followups(self.db, campaign_id, ACCOUNTS, options.pop("message_for", followup),
                                        now=MONDAY + timedelta(days=days_later, hours=3), **options)

    def test_a_followup_waits_for_approval_and_its_day_then_goes_out_in_the_same_conversation(self):
        campaign_id = self.started()
        self.assertEqual(self.plan(campaign_id)["planned"], 2)
        planned = self.db.execute("select * from actions where step = 2 order by person_id").fetchall()
        # Four working days after Monday is Friday; same sender; not approved yet.
        self.assertEqual({row["due_at"] for row in planned}, {"2026-12-11T08:00:00Z", "2026-12-11T08:12:00Z"})
        self.assertEqual({(row["account_id"], row["approved"], row["tool_id"]) for row in planned}, {("acct-a", 0, "linkedin.reply")})

        friday = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=friday)["sent"], 0)       # not approved
        campaigns.approve(self.db, campaign_id)
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=friday - timedelta(days=1))["sent"], 0)   # not due
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=friday)["sent"], 2)

        sent = self.gateway.calls[-1]
        first = self.gateway.calls[0]
        self.assertEqual(sent["tool_id"], "linkedin.reply")
        self.assertEqual(sent["account_id"], "acct-a")
        self.assertIn(sent["args"]["user_id"], {call["args"]["user_id"] for call in self.gateway.calls[:2]})
        self.assertTrue(sent["args"]["chat_id"].startswith("chat-ACoAA"))
        self.assertTrue(sent["args"]["text"].startswith("Relance 2"))
        self.assertNotEqual(sent["idempotency_key"], first["idempotency_key"])

    def test_drafts_lists_what_is_waiting_in_sending_order_with_local_times(self):
        campaign_id = self.started(channel="email", count=2)
        settings.change(self.db, {"timezone": "Europe/Paris"})
        self.assertEqual(self.plan(campaign_id)["planned"], 2)
        listed = campaigns.drafts(self.db, campaign_id)
        # Which of the two people goes first is not fixed; the order by send time is.
        self.assertEqual([(d["step"], d["channel"], d["account_id"], d["send_at"], d["approved"], d["subject"]) for d in listed], [
            (2, "Email", "acct-a", "Fri 11 Dec 08:00", 0, "Re: Bonjour"),
            (2, "Email", "acct-a", "Fri 11 Dec 08:12", 0, "Re: Bonjour"),
        ])
        self.assertEqual({d["person"] for d in listed}, {"Recruteur 1", "Recruteur 2"})
        self.assertTrue(all(d["text"] == f"Relance 2 pour {d['person']}" for d in listed))
        campaigns.approve(self.db, campaign_id)
        self.assertEqual({d["approved"] for d in campaigns.drafts(self.db, campaign_id)}, {1})

    def test_planning_twice_never_queues_two_messages_for_one_person(self):
        campaign_id = self.started()
        self.assertEqual(self.plan(campaign_id)["planned"], 2)
        self.assertEqual(self.plan(campaign_id)["planned"], 0)
        self.assertEqual(self.plan(campaign_id, days_later=1)["planned"], 0)
        self.assertEqual(self.db.execute("select count(*) from actions where step = 2").fetchone()[0], 2)

    def test_a_reply_cancels_the_followup_and_none_is_planned_afterwards(self):
        campaign_id = self.started()
        self.plan(campaign_id)
        campaigns.approve(self.db, campaign_id)
        chat = self.db.execute("select thread_ref, person_id from actions where step = 1 order by person_id limit 1").fetchone()
        self.gateway.events = [{"id": 1, "type": "message.new", "account_id": "acct-a", "chat_id": chat["thread_ref"], "is_sender": False}]
        self.assertEqual(inbox.poll(self.db, self.gateway, now=MONDAY + timedelta(days=1))["replies"], 1)

        friday = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=friday)["sent"], 1)       # only the person who stayed silent
        sent_to = {call["args"]["chat_id"] for call in self.gateway.calls if call["tool_id"] == "linkedin.reply"}
        self.assertNotIn(chat["thread_ref"], sent_to)
        report = self.plan(campaign_id, days_later=10)
        self.assertEqual(self.db.execute("select count(*) from actions where person_id = ? and status = 'planned'", (chat["person_id"],)).fetchone()[0], 0)
        self.assertEqual(report["planned"], 1)                                                     # step 3 for the other person only

    def test_an_opt_out_or_a_missing_draft_plans_nothing(self):
        campaign_id = self.started()
        one, two = [row["person_id"] for row in self.db.execute("select person_id from enrollments order by person_id")]
        registry.suppress(self.db, one, "opt-out")                 # stops the enrollment: the person is no longer considered
        report = self.plan(campaign_id, message_for=lambda person, previous: None)
        self.assertEqual((report["planned"], report["skipped"]), (0, {"no_draft": 1}))
        self.assertEqual(self.plan(campaign_id)["planned"], 1)
        self.assertEqual(self.db.execute("select person_id from actions where step = 2").fetchone()["person_id"], two)

    def test_an_unconfirmed_send_is_never_followed_up_automatically(self):
        self.gateway.outcome = "unknown_outcome"
        campaign_id = self.started(count=1)
        report = self.plan(campaign_id, days_later=5)
        self.assertEqual((report["planned"], report["skipped"]), (0, {"previous_not_confirmed": 1}))

    def test_the_sequence_ends_after_the_last_step_and_the_person_is_then_previously_contacted(self):
        campaign_id = self.started(count=1)
        person_id = self.db.execute("select person_id from enrollments").fetchone()["person_id"]
        self.plan(campaign_id, max_steps=2)
        campaigns.approve(self.db, campaign_id)
        runner.run_due(self.db, self.gateway, "w1", now=datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc))

        # Straight after the last message nothing more is planned, and the enrollment stays open for a late reply.
        soon = campaigns.plan_followups(self.db, campaign_id, ACCOUNTS, followup, max_steps=2, now=datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc))
        self.assertEqual((soon["planned"], soon["completed"]), (0, 0))
        self.assertEqual(registry.classify_person(self.db, person_id), registry.ACTIVE)
        later = campaigns.plan_followups(self.db, campaign_id, ACCOUNTS, followup, max_steps=2, now=datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))
        self.assertEqual((later["planned"], later["completed"]), (0, 1))
        self.assertEqual(registry.classify_person(self.db, person_id), registry.CONTACTED)
        self.assertEqual(len(self.gateway.calls), 2)

    def test_an_email_followup_stays_in_the_thread(self):
        campaign_id = self.started(channel="email", count=1)
        self.plan(campaign_id)
        action = self.db.execute("select tool_id, args from actions where step = 2").fetchone()
        args = json.loads(action["args"])
        self.assertEqual(action["tool_id"], "email.send")
        self.assertEqual((args["to"], args["subject"], args["reply_to_provider_id"]), (["r1@cabinet1.fr"], "Re: Bonjour", "em-1"))

    def test_the_sender_keeps_the_conversation_and_no_room_defers(self):
        campaign_id = self.started()
        busy = [{"id": "acct-a", "daily_capacity": 0, "eligible": True}, {"id": "acct-b", "daily_capacity": 50, "eligible": True}]
        report = campaigns.plan_followups(self.db, campaign_id, busy, followup, now=MONDAY + timedelta(hours=3))
        self.assertEqual((report["planned"], report["deferred_no_capacity"]), (0, 2))


class UpgradeTests(unittest.TestCase):
    def test_a_database_from_the_first_version_gains_the_step_column_and_keeps_its_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "outbound.db"
            old = sqlite3.connect(str(path))
            schema = (Path(__file__).resolve().parents[1] / "assets" / "schema.sql").read_text()
            old.executescript(schema.replace("  step            integer not null default 1,\n", ""))
            old.execute("insert into meta (key, value) values ('schema_version', '1')")
            old.execute("insert into persons (id, created_at) values ('p1', '2026-12-01T00:00:00Z')")
            old.execute("insert into campaigns (id, name, channel, created_at) values ('c1', 'c', 'linkedin', '2026-12-01T00:00:00Z')")
            old.execute("insert into actions (id, campaign_id, person_id, account_id, tool_id, args, due_at, status, updated_at) "
                        "values ('a1', 'c1', 'p1', 'acct-a', 'linkedin.send_message', '{}', '2026-12-01T09:00:00Z', 'sent', '2026-12-01T09:00:00Z')")
            old.commit()
            self.assertNotIn("step", [row[1] for row in old.execute("pragma table_info(actions)")])
            old.close()

            for _ in range(2):                         # opening it again changes nothing further
                db = connect(path)
                self.assertEqual(db.execute("select step, status from actions where id = 'a1'").fetchone()["step"], 1)
                self.assertEqual(db.execute("select value from meta where key = 'schema_version'").fetchone()["value"], SCHEMA_VERSION)
                db.close()


if __name__ == "__main__":
    unittest.main()
