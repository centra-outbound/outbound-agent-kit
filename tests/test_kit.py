"""Tests for the agent kit. Standard library only: python3 -m unittest discover kit/tests"""
import json
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from kit import allocator, campaigns, identity, registry, runner, settings  # noqa: E402
from kit.db import connect  # noqa: E402
from kit.gateway import GatewayUnavailable  # noqa: E402

MONDAY = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
ACCOUNTS = [{"id": "acct-a", "daily_capacity": 2, "eligible": True}, {"id": "acct-b", "daily_capacity": 2, "eligible": True}]


class FakeGateway:
    """Behaves like the gateway where it matters: idempotent sends and contact history by identifier."""

    def __init__(self):
        self.executions = {}      # idempotency key -> envelope
        self.history = {}         # normalised linkedin id -> [contact]
        self.sends = 0
        self.down = False
        self.next_status = "completed"
        self.history_down = False

    def call(self, tool, payload=None):
        payload = payload or {}
        if self.down:
            raise GatewayUnavailable("down")
        if tool == "execute_tool":
            key = payload["idempotency_key"]
            if key in self.executions:
                return self.executions[key]
            status = self.next_status
            envelope = {"status": status, "execution_id": f"exec-{len(self.executions) + 1}"}
            if status == "completed":
                self.sends += 1
                envelope["cost"] = {"charged_micros": 60000, "currency": "USD"}
            if status in ("completed", "unknown_outcome"):
                person = identity.normalize_linkedin(payload["args"]["user_id"])
                self.history.setdefault(person, []).append({"execution_id": envelope["execution_id"], "status": status, "at": "2026-12-07T09:00:00Z"})
            if status not in ("completed", "unknown_outcome", "pending"):
                envelope = {"status": status, "error": {"code": status}}
                return envelope
            self.executions[key] = envelope
            return envelope
        if tool == "check_contact_history":
            if self.history_down:
                return {"status": "failed", "error": {"code": "internal_error"}}
            results = [
                {"identifier": value, "channel": "linkedin", "suppressed": False, "contacts": self.history.get(identity.normalize_linkedin(value), [])}
                for value in payload.get("linkedin", [])
            ] + [{"identifier": value, "channel": "email", "suppressed": False, "contacts": []} for value in payload.get("emails", [])]
            return {"status": "completed", "data": {"results": results}}
        raise AssertionError(tool)


def person(index, provider, **extra):
    return {"provider_id": f"{provider}-{index}", "name": f"Recruteur {index}", "company": f"Cabinet {index}", "linkedin": f"https://www.linkedin.com/in/recruteur-{index}/", **extra}


def draft(person_row, alias):
    return {"user_id": alias["value"], "text": f"Bonjour {person_row['display_name']}"}


class KitTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / "outbound.db"
        self.db = connect(self.path)
        settings.change(self.db, {"timezone": "UTC"})
        self.gateway = FakeGateway()

    def tearDown(self):
        self.db.close()
        self.folder.cleanup()

    def enroll(self, list_id, name="Campagne", gateway="default", accounts=ACCOUNTS):
        campaign_id = campaigns.create_campaign(self.db, name, "linkedin", now=MONDAY)
        report = campaigns.enroll(self.db, campaign_id, list_id, accounts, draft, gateway=self.gateway if gateway == "default" else gateway, now=MONDAY)
        return campaign_id, report


class IdentityTests(unittest.TestCase):
    def test_linkedin_spellings_agree_and_member_ids_keep_case(self):
        same = {identity.normalize_linkedin(v) for v in [
            "https://www.linkedin.com/in/Ang%C3%A9line-X/?utm=1", "linkedin.com/in/angéline-x", "https://fr.linkedin.com/in/angéline-x/"]}
        self.assertEqual(len(same), 1)
        self.assertEqual(identity.normalize_linkedin("https://www.linkedin.com/in/ACoAAB1234567890/"), "ACoAAB1234567890")
        self.assertEqual(identity.normalize_email("  Jane@Example.COM "), "jane@example.com")

    def test_name_key_ignores_accents_and_needs_both_parts(self):
        self.assertEqual(identity.name_key("Angéline Dupont", "Cabinet RH"), identity.name_key("angeline  dupont", "cabinet rh"))
        self.assertIsNone(identity.name_key("Angéline Dupont", ""))


class ImportTests(KitTest):
    def test_overlapping_lists_from_two_providers_a_week_apart(self):
        first = registry.import_list(self.db, "recruteurs-s1", "provider-a", [person(i, "a") for i in range(1, 6)], now=MONDAY)
        self.assertEqual(first["counts"][registry.NEW], 5)

        # Contact two of them, suppress one.
        campaign_id, _ = self.enroll(first["list_id"], accounts=[{"id": "acct-a", "daily_capacity": 2, "eligible": True}])
        campaigns.approve(self.db, campaign_id)
        runner.run_due(self.db, self.gateway, "w1", now=MONDAY + timedelta(hours=2))
        third = self.db.execute("select person_id from aliases where value like '%recruteur-3'").fetchone()["person_id"]
        registry.suppress(self.db, third, "opt-out")

        # A week later another provider returns three known people (different IDs, different URL spelling) and two new ones.
        second_records = [
            {"provider_id": "b-901", "name": "Recruteur 1", "company": "Cabinet 1", "linkedin": "linkedin.com/in/Recruteur-1"},
            {"provider_id": "b-903", "name": "Recruteur 3", "company": "Cabinet 3", "linkedin": "https://fr.linkedin.com/in/recruteur-3"},
            {"provider_id": "b-905", "name": "Recruteur 5", "company": "Cabinet 5", "linkedin": "https://www.linkedin.com/in/recruteur-5/"},
            person(6, "b"),
            person(7, "b"),
        ]
        second = registry.import_list(self.db, "recruteurs-s2", "provider-b", second_records, now=MONDAY + timedelta(days=7))
        counts = second["counts"]
        self.assertEqual(counts[registry.NEW], 2)
        self.assertEqual(counts[registry.SUPPRESSED], 1)
        self.assertEqual(counts[registry.CONTACTED] + counts[registry.ACTIVE], 2)
        self.assertEqual(self.db.execute("select count(*) from persons").fetchone()[0], 7)

        # Only the two new people can be enrolled in a second campaign.
        _, report = self.enroll(second["list_id"], name="Campagne 2")
        self.assertEqual(report["enrolled"], 2)
        self.assertEqual(sum(report["excluded"].values()), 3)

    def test_same_name_and_company_is_flagged_not_merged(self):
        registry.import_list(self.db, "l1", "a", [person(1, "a")], now=MONDAY)
        again = registry.import_list(self.db, "l2", "b", [{"provider_id": "b-1", "name": "recruteur 1", "company": "CABINET 1", "linkedin": "https://www.linkedin.com/in/someone-else/"}], now=MONDAY)
        self.assertEqual(again["counts"][registry.AMBIGUOUS], 1)
        self.assertEqual(self.db.execute("select count(*) from persons").fetchone()[0], 1)
        self.assertEqual(len(registry.open_reviews(self.db)), 1)
        self.assertEqual(self.db.execute("select count(*) from list_members where list_id = ?", (again["list_id"],)).fetchone()[0], 0)

    def test_unverified_email_never_merges_and_verified_email_does(self):
        registry.import_list(self.db, "l1", "a", [{"provider_id": "a-1", "name": "A", "company": "X", "email": "info@cabinet.fr", "email_verified": True}], now=MONDAY)
        weak = registry.import_list(self.db, "l2", "b", [{"provider_id": "b-1", "name": "B", "company": "Y", "email": "INFO@cabinet.fr"}], now=MONDAY)
        self.assertEqual(weak["counts"][registry.AMBIGUOUS], 1)
        strong = registry.import_list(self.db, "l3", "c", [{"provider_id": "c-1", "name": "A", "company": "X", "email": "Info@Cabinet.fr", "email_verified": True}], now=MONDAY)
        self.assertEqual(strong["counts"][registry.EXISTING], 1)
        self.assertEqual(self.db.execute("select count(*) from persons").fetchone()[0], 1)

    def test_identifiers_pointing_at_two_people_go_to_review(self):
        registry.import_list(self.db, "l1", "a", [
            {"provider_id": "a-1", "name": "A", "company": "X", "linkedin": "linkedin.com/in/a"},
            {"provider_id": "a-2", "name": "B", "company": "Y", "email": "b@y.fr", "email_verified": True},
        ], now=MONDAY)
        mixed = registry.import_list(self.db, "l2", "b", [{"provider_id": "b-1", "name": "?", "company": "?", "linkedin": "linkedin.com/in/a", "email": "b@y.fr", "email_verified": True}], now=MONDAY)
        self.assertEqual(mixed["counts"][registry.AMBIGUOUS], 1)

    def test_provider_ids_are_not_compared_across_providers_and_records_without_identifiers_are_counted(self):
        registry.import_list(self.db, "l1", "a", [{"provider_id": "42", "name": "A", "company": "X", "linkedin": "linkedin.com/in/a"}], now=MONDAY)
        other = registry.import_list(self.db, "l2", "b", [
            {"provider_id": "42", "name": "Z", "company": "W", "linkedin": "linkedin.com/in/z"},
            {"provider_id": "43", "name": "No Identifier", "company": "W"},
        ], now=MONDAY)
        self.assertEqual(other["counts"][registry.NEW], 1)
        self.assertEqual(other["counts"]["skipped_no_identifier"], 1)

    def test_registry_survives_a_restart(self):
        registry.import_list(self.db, "l1", "a", [person(1, "a")], now=MONDAY)
        self.db.close()
        self.db = connect(self.path)
        settings.change(self.db, {"timezone": "UTC"})
        again = registry.import_list(self.db, "l2", "b", [person(1, "b")], now=MONDAY)
        self.assertEqual(again["counts"][registry.EXISTING], 1)


class AllocatorTests(unittest.TestCase):
    def setUp(self):
        self.values = dict(settings.DEFAULTS, timezone="Europe/Paris")
        self.window = settings.Window(self.values)

    def slot(self, accounts, booked, not_before, kind="linkedin_message"):
        return allocator.next_slot(accounts, kind, booked, self.values, self.window, not_before)

    def paris(self, day, hour, minute=0):
        return datetime(2026, 12, day, hour, minute, tzinfo=self.window.zone)

    def test_earliest_account_wins_and_ties_are_deterministic(self):
        early = self.paris(7, 6)
        self.assertEqual(self.slot(ACCOUNTS, {}, early), ("acct-a", self.paris(7, 8)))
        full_a = {("acct-a", "linkedin_message", "2026-12-07"): [2, self.paris(7, 13)]}
        self.assertEqual(self.slot(ACCOUNTS, full_a, early), ("acct-b", self.paris(7, 8)))

    def test_two_accounts_booked_for_two_weeks_lose_to_one_free_sooner(self):
        booked = {(account, "linkedin_message", f"2026-12-{day:02d}"): [2, self.paris(day, 13)] for account in ("acct-a", "acct-b") for day in range(7, 21)}
        accounts = ACCOUNTS + [{"id": "acct-c", "daily_capacity": 1, "eligible": True}]
        booked[("acct-c", "linkedin_message", "2026-12-07")] = [1, self.paris(7, 8)]
        self.assertEqual(self.slot(accounts, booked, self.paris(7, 6)), ("acct-c", self.paris(8, 8)))

    def test_weekends_are_skipped_and_no_eligible_account_defers(self):
        saturday = self.paris(12, 10)
        self.assertEqual(self.slot(ACCOUNTS, {}, saturday), ("acct-a", self.paris(14, 8)))
        self.assertIsNone(self.slot([{"id": "x", "daily_capacity": 5, "eligible": False}], {}, saturday))
        self.assertIsNone(self.slot([], {}, saturday))

    def test_default_limits_are_25_messages_25_emails_and_20_invitations_a_day_per_account(self):
        for kind, limit in (("email", 25), ("linkedin_message", 25), ("linkedin_invitation", 20)):
            booked, days = {}, []
            for _ in range(limit + 1):
                account_id, due = self.slot([{"id": "acct-a", "eligible": True}], booked, self.paris(7, 6), kind=kind)
                allocator.book(booked, account_id, kind, due, self.window)
                days.append(due.astimezone(self.window.zone).date().day)
            self.assertEqual((days.count(7), days.count(8)), (limit, 1), kind)

    def test_each_kind_of_action_has_its_own_count(self):
        booked = {("acct-a", "linkedin_message", "2026-12-07"): [25, self.paris(7, 17, 36)]}
        account = [{"id": "acct-a", "eligible": True}]
        self.assertEqual(self.slot(account, booked, self.paris(7, 6))[1], self.paris(8, 8))
        self.assertEqual(self.slot(account, booked, self.paris(7, 6), kind="linkedin_invitation")[1], self.paris(7, 8))

    def test_a_day_is_spread_over_the_window_and_never_planned_outside_it(self):
        booked, account, times = {}, [{"id": "acct-a", "eligible": True}], []
        for _ in range(25):
            account_id, due = self.slot(account, booked, self.paris(7, 6))
            allocator.book(booked, account_id, "linkedin_message", due, self.window)
            times.append(due.astimezone(self.window.zone))
        self.assertEqual((times[0], times[1], times[-1]), (self.paris(7, 8), self.paris(7, 8, 24), self.paris(7, 17, 36)))
        # Planning in the afternoon uses what is left of today, then tomorrow; planning after hours starts tomorrow.
        booked, times = {}, []
        for _ in range(6):
            account_id, due = self.slot(account, booked, self.paris(7, 16))
            allocator.book(booked, account_id, "linkedin_message", due, self.window)
            times.append(due.astimezone(self.window.zone))
        self.assertEqual(times, [self.paris(7, 16), self.paris(7, 16, 24), self.paris(7, 16, 48), self.paris(7, 17, 12), self.paris(7, 17, 36), self.paris(8, 8)])
        self.assertEqual(self.slot(account, {}, self.paris(7, 18))[1], self.paris(8, 8))

    def test_a_limit_the_user_changed_applies_and_zero_stops_that_kind(self):
        account = [{"id": "acct-a", "eligible": True}]
        booked = {("acct-a", "email", "2026-12-07"): [25, self.paris(7, 17, 36)]}
        more = dict(self.values, emails_per_day=40)
        self.assertEqual(allocator.next_slot(account, "email", booked, more, self.window, self.paris(7, 6))[1].astimezone(self.window.zone).date().day, 7)
        self.assertIsNone(allocator.next_slot(account, "email", {}, dict(self.values, emails_per_day=0), self.window, self.paris(7, 6)))


class SettingsTests(KitTest):
    def test_defaults_hold_until_the_user_changes_them_and_changes_survive_a_restart(self):
        values = settings.load(self.db)
        self.assertEqual((values["send_from"], values["send_until"], values["send_days"]), ("08:00", "18:00", "mon,tue,wed,thu,fri"))
        self.assertEqual((values["emails_per_day"], values["linkedin_messages_per_day"], values["linkedin_invitations_per_day"], values["linkedin_inmails_per_month"]), (25, 25, 20, 50))
        settings.change(self.db, {"linkedin_invitations_per_day": "15", "send_days": "Fri, mon"})
        self.db.close()
        self.db = connect(self.path)
        values = settings.load(self.db)
        self.assertEqual((values["linkedin_invitations_per_day"], values["send_days"], values["emails_per_day"]), (15, "mon,fri", 25))

    def test_a_bad_value_is_refused_and_changes_nothing(self):
        for bad in ({"timezone": "Paris"}, {"emails_per_day": "many"}, {"send_from": "8am"}, {"send_from": "19:00"}, {"send_days": "weekdays"}, {"inbox_limit": "5"},
                    {"emails_per_day": "30", "sequence_steps": "0"}):
            with self.assertRaises(settings.SettingsError):
                settings.change(self.db, bad)
        self.assertEqual(settings.load(self.db), dict(settings.DEFAULTS, timezone="UTC"))

    def test_nothing_is_planned_or_sent_before_the_time_zone_is_known(self):
        self.db.execute("delete from meta where key = 'setting.timezone'")
        imported = registry.import_list(self.db, "l1", "a", [person(1, "a")], now=MONDAY)
        with self.assertRaises(settings.SettingsError):
            self.enroll(imported["list_id"])
        with self.assertRaises(settings.SettingsError):
            runner.run_due(self.db, self.gateway, "w1", now=MONDAY)


class EnrollmentTests(KitTest):
    def test_nothing_is_sendable_until_approved(self):
        imported = registry.import_list(self.db, "l1", "a", [person(i, "a") for i in range(1, 4)], now=MONDAY)
        campaign_id, report = self.enroll(imported["list_id"])
        self.assertEqual(report["enrolled"], 3)
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=MONDAY + timedelta(hours=2))["sent"], 0)
        self.assertEqual(campaigns.approve(self.db, campaign_id), 3)
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=MONDAY + timedelta(hours=6))["sent"], 3)

    def test_capacity_spreads_over_accounts_and_days_and_keeps_the_sender(self):
        imported = registry.import_list(self.db, "l1", "a", [person(i, "a") for i in range(1, 8)], now=MONDAY)
        _, report = self.enroll(imported["list_id"])
        self.assertEqual(report["enrolled"], 7)
        per_slot = {(row["account_id"], row["day"]): row["n"] for row in self.db.execute(
            "select account_id, substr(due_at,1,10) as day, count(*) as n from actions group by 1, 2")}
        self.assertEqual(per_slot, {("acct-a", "2026-12-07"): 2, ("acct-b", "2026-12-07"): 2, ("acct-a", "2026-12-08"): 2, ("acct-b", "2026-12-08"): 1})
        mismatched = self.db.execute("select count(*) from actions a join enrollments e on e.person_id = a.person_id where e.account_id <> a.account_id").fetchone()[0]
        self.assertEqual(mismatched, 0)

    def test_no_capacity_defers_instead_of_forcing(self):
        imported = registry.import_list(self.db, "l1", "a", [person(1, "a")], now=MONDAY)
        _, report = self.enroll(imported["list_id"], accounts=[{"id": "acct-a", "daily_capacity": 3, "eligible": False}])
        self.assertEqual(report, {"enrolled": 0, "excluded": {}, "deferred_no_capacity": 1})

    def test_unresolved_gateway_history_is_not_treated_as_clean(self):
        imported = registry.import_list(self.db, "l1", "a", [person(1, "a")], now=MONDAY)
        self.gateway.history_down = True
        _, report = self.enroll(imported["list_id"])
        self.assertEqual(report["enrolled"], 0)
        self.assertEqual(report["excluded"], {"history_unresolved": 1})

        self.gateway.history_down = False
        self.gateway.down = True
        _, report = self.enroll(imported["list_id"], name="Campagne 2")
        self.assertEqual(report["excluded"], {"history_unresolved": 1})

    def test_gateway_history_excludes_people_this_database_never_contacted(self):
        imported = registry.import_list(self.db, "l1", "a", [person(1, "a"), person(2, "a")], now=MONDAY)
        self.gateway.history["linkedin.com/in/recruteur-1"] = [{"execution_id": "exec-old", "status": "completed", "at": "2026-11-01T09:00:00Z"}]
        _, report = self.enroll(imported["list_id"])
        self.assertEqual(report["enrolled"], 1)
        self.assertEqual(report["excluded"], {registry.CONTACTED: 1})


class RunnerTests(KitTest):
    def ready(self, count=1):
        imported = registry.import_list(self.db, "l1", "a", [person(i, "a") for i in range(1, count + 1)], now=MONDAY)
        campaign_id, _ = self.enroll(imported["list_id"], accounts=[{"id": "acct-a", "daily_capacity": 50, "eligible": True}])
        campaigns.approve(self.db, campaign_id)
        return campaign_id

    def test_a_crash_after_sending_does_not_send_twice(self):
        self.ready()
        later = MONDAY + timedelta(hours=2)
        # The send reaches the gateway but the worker dies before recording it.
        action = runner._claim(self.db, "w1", later)
        self.gateway.call("execute_tool", {"tool_id": action["tool_id"], "args": json.loads(action["args"]), "account_id": action["account_id"], "idempotency_key": action["id"]})
        self.assertEqual(runner.run_due(self.db, self.gateway, "w2", now=later + timedelta(minutes=1))["sent"], 0)
        # Once the lease runs out another worker repeats the call with the same key.
        self.assertEqual(runner.run_due(self.db, self.gateway, "w2", now=later + timedelta(minutes=11))["sent"], 1)
        self.assertEqual(self.gateway.sends, 1)

    def test_nothing_leaves_outside_the_sending_window_and_it_goes_when_the_window_opens(self):
        self.ready()
        settings.change(self.db, {"timezone": "Europe/Paris"})
        for closed in (datetime(2026, 12, 7, 19, 0, tzinfo=timezone.utc),      # Monday 20:00 in Paris
                       datetime(2026, 12, 8, 6, 30, tzinfo=timezone.utc),      # Tuesday 07:30 in Paris
                       datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)):    # Saturday
            summary = runner.run_due(self.db, self.gateway, "w1", now=closed)
            self.assertEqual((summary["sent"], summary.get("outside_sending_window")), (0, True))
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=datetime(2026, 12, 8, 7, 0, tzinfo=timezone.utc))["sent"], 1)

    def test_two_workers_never_process_the_same_action(self):
        self.ready(count=30)
        later = MONDAY + timedelta(hours=6)      # by then all thirty, spread over the morning, are due
        results = []

        def work(name):
            db = connect(self.path)
            results.append(runner.run_due(db, self.gateway, name, now=later))
            db.close()

        threads = [threading.Thread(target=work, args=(f"w{i}",)) for i in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(r["sent"] for r in results), 30)
        self.assertEqual(self.gateway.sends, 30)
        self.assertEqual(self.db.execute("select count(distinct execution_id) from actions where status = 'sent'").fetchone()[0], 30)

    def test_unknown_outcome_counts_as_contact_and_is_never_resent(self):
        self.ready()
        self.gateway.next_status = "unknown_outcome"
        later = MONDAY + timedelta(hours=2)
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=later)["unknown"], 1)
        self.gateway.next_status = "completed"
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=later + timedelta(days=3))["sent"], 0)
        person_id = self.db.execute("select person_id from actions").fetchone()["person_id"]
        self.assertEqual(registry.classify_person(self.db, person_id), registry.ACTIVE)
        self.assertEqual(self.db.execute("select status from contact_log").fetchone()["status"], "unknown_outcome")

    def test_suppression_after_planning_cancels_the_send(self):
        self.ready()
        person_id = self.db.execute("select person_id from actions").fetchone()["person_id"]
        self.db.execute("update actions set status = 'planned' where 1 = 1")
        self.db.execute("insert into suppressed (person_id, reason, at) values (?, 'late opt-out', '2026-12-07T08:30:00Z')", (person_id,))
        summary = runner.run_due(self.db, self.gateway, "w1", now=MONDAY + timedelta(hours=2))
        self.assertEqual((summary["cancelled"], self.gateway.sends), (1, 0))

    def test_gateway_down_leaves_the_action_to_retry_with_the_same_key(self):
        self.ready()
        later = MONDAY + timedelta(hours=2)
        self.gateway.down = True
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=later)["retry_later"], 1)
        self.gateway.down = False
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=later + timedelta(minutes=11))["sent"], 1)

    def test_a_temporary_refusal_defers_to_the_next_day_and_a_suppression_refusal_stops_the_person(self):
        self.ready(count=2)
        later = MONDAY + timedelta(hours=2)
        self.gateway.next_status = "rate_limited"
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=later, limit=1)["deferred"], 1)
        self.assertEqual(self.db.execute("select count(*) from actions where status = 'planned' and due_at > '2026-12-08'").fetchone()[0], 1)

        self.gateway.next_status = "permission_denied"
        self.assertEqual(runner.run_due(self.db, self.gateway, "w1", now=later, limit=1)["failed"], 1)
        self.assertEqual(self.db.execute("select count(*) from enrollments where state = 'stopped'").fetchone()[0], 1)


class RecoveryTests(KitTest):
    def test_lost_local_state_is_rebuilt_from_gateway_receipts_without_resending(self):
        records = [person(i, "a") for i in range(1, 4)]
        imported = registry.import_list(self.db, "l1", "a", records, now=MONDAY)
        campaign_id, _ = self.enroll(imported["list_id"], accounts=[{"id": "acct-a", "daily_capacity": 50, "eligible": True}])
        campaigns.approve(self.db, campaign_id)
        runner.run_due(self.db, self.gateway, "w1", now=MONDAY + timedelta(hours=2))
        self.assertEqual(self.gateway.sends, 3)

        # The local database is lost entirely.
        self.db.close()
        self.path.unlink()
        for suffix in ("-wal", "-shm"):
            Path(str(self.path) + suffix).unlink(missing_ok=True)
        self.db = connect(self.path)
        settings.change(self.db, {"timezone": "UTC"})

        again = registry.import_list(self.db, "l1", "a", records + [person(9, "a")], now=MONDAY + timedelta(days=1))
        self.assertEqual(again["counts"][registry.NEW], 4)       # locally they all look new
        self.assertEqual(campaigns.reconcile(self.db, self.gateway), {"checked": 4, "recovered": 3})

        campaign_id, report = self.enroll(again["list_id"], name="Campagne bis", accounts=[{"id": "acct-a", "daily_capacity": 50, "eligible": True}])
        self.assertEqual(report["enrolled"], 1)
        campaigns.approve(self.db, campaign_id)
        runner.run_due(self.db, self.gateway, "w1", now=MONDAY + timedelta(days=1, hours=2))
        self.assertEqual(self.gateway.sends, 4)                   # only the new person was contacted


if __name__ == "__main__":
    unittest.main()
