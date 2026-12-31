"""The weekly invitation cap: counted outcomes, the trimmed run limit and the early stop."""

import contextlib
import io
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server_runner  # noqa: E402
from runner.scout import scout_linkedin  # noqa: E402
from runner.scout.invite_store import ATTEMPT_FORMAT, InviteStore  # noqa: E402
from runner.scout.scout_linkedin import WEEKLY_LIMIT, run  # noqa: E402

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone(timedelta(hours=1)))
# Point the note config files at nothing, so the host's own notes.txt and derived pitches are not used.
ISOLATED_NOTES = {"SERVER_RUNNER_SCOUT_NOTES": str(Path(tempfile.gettempdir()) / "server-runner-no-notes.txt"),
                  "SERVER_RUNNER_SCOUT_NOTES_UK": str(Path(tempfile.gettempdir()) / "server-runner-no-notes.txt"),
                  "SERVER_RUNNER_SCOUT_RECRUITERS": str(Path(tempfile.gettempdir()) / "server-runner-no-notes.txt"),
                  "SERVER_RUNNER_SCOUT_PITCHES": str(Path(tempfile.gettempdir()) / "server-runner-no-notes.txt"),
                  "SERVER_RUNNER_SCOUT_DERIVED": ""}


def person(index):
    return {"profile_url": f"https://www.linkedin.com/in/week-{index}", "slug": f"week-{index}",
            "name": f"Person {index}", "tier": 1, "stack": 1, "headline": "Recruiter", "location": "Kyiv",
            "hiring": False}


class FakeBrowser:
    def call(self, *args, **kwargs):
        return {}

    def close(self):
        pass


def record_at(store, index, outcome, when):
    store.record(person(index), outcome)
    stamp = when if isinstance(when, str) else when.strftime(ATTEMPT_FORMAT)
    with closing(store.connect()) as database, database:
        database.execute("UPDATE invites SET attempted_at = ? WHERE profile_url = ?",
                         (stamp, person(index)["profile_url"]))


class WeeklyStoreTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = InviteStore(Path(directory.name) / "invites.sqlite3")

    def test_sent_and_unconfirmed_inside_the_window_count_and_failures_do_not(self):
        record_at(self.store, 1, "sent", NOW - timedelta(days=1))
        record_at(self.store, 2, "unconfirmed", NOW - timedelta(days=6, hours=23))
        record_at(self.store, 3, "no_dialog", NOW - timedelta(hours=1))
        record_at(self.store, 4, "limit_reached", NOW - timedelta(hours=1))
        record_at(self.store, 5, "sent", NOW - timedelta(days=7, minutes=1))
        self.assertEqual(self.store.sent_since(NOW - timedelta(days=7)), 2)

    def test_a_stamp_in_another_offset_is_compared_as_a_moment(self):
        # 10:30 UTC is 11:30 at +01:00, inside a window that starts at 11:00 +01:00.
        record_at(self.store, 1, "sent", datetime(2026, 3, 10, 10, 30, tzinfo=timezone.utc))
        self.assertEqual(self.store.sent_since(datetime(2026, 3, 10, 11, 0, tzinfo=NOW.tzinfo)), 1)

    def test_an_unreadable_stamp_is_counted(self):
        record_at(self.store, 1, "sent", "yesterday")
        self.assertEqual(self.store.sent_since(NOW - timedelta(days=7)), 1)

    def test_record_writes_a_stamp_the_count_can_read(self):
        self.store.record(person(1), "sent")
        self.assertEqual(self.store.sent_since(datetime.now().astimezone() - timedelta(minutes=5)), 1)
        self.assertEqual(self.store.sent_since(datetime.now().astimezone() + timedelta(minutes=5)), 0)

    def test_recent_notes_returns_only_recent_ones_with_a_note(self):
        now = datetime.now().astimezone()
        for index, (note, age) in enumerate([("Hi A, x", 1), ("", 1), ("Hi C, y", 40)], start=1):
            entry = dict(person(index), note=note)
            self.store.record(entry, "sent")
            with closing(self.store.connect()) as database, database:
                database.execute("UPDATE invites SET attempted_at = ?, note = ? WHERE profile_url = ?",
                                 ((now - timedelta(days=age)).strftime(ATTEMPT_FORMAT), note,
                                  entry["profile_url"]))
        self.assertEqual(self.store.recent_notes(30), [("Person 1", "Hi A, x")])

    def test_the_schema_is_unchanged(self):
        with closing(sqlite3.connect(self.store.path)) as database:
            columns = [row[1] for row in database.execute("PRAGMA table_info(invites)")]
        self.assertEqual(columns, ["profile_url", "name", "outcome", "attempted_at", "headline", "location",
                                   "tier", "note"])


class WeeklyRunTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = InviteStore(Path(directory.name) / "invites.sqlite3")
        self.today = NOW.date()
        self.attach = self.start(patch.object(scout_linkedin.cdp, "attach", return_value=FakeBrowser()))
        self.start(patch.object(scout_linkedin.time, "sleep"))
        self.start(patch.object(scout_linkedin, "browser_lock", return_value=contextlib.nullcontext()))
        self.start(patch.object(scout_linkedin, "collect", return_value=[person(i) for i in range(1, 40)]))

    def start(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def already_sent(self, count, outcome="sent", age=timedelta(days=1)):
        for index in range(100, 100 + count):
            record_at(self.store, index, outcome, NOW - age)

    def run_with(self, outcome="sent", **kwargs):
        options = {"limit": 30, "pause": False, "today": self.today, "now": NOW, "weekly_limit": 10}
        options.update(kwargs)
        with patch.object(scout_linkedin, "invite", return_value=outcome) as invite_call, \
                contextlib.redirect_stderr(io.StringIO()):
            return run(self.store, "brief", **options), invite_call

    def test_the_run_limit_is_cut_to_what_the_week_leaves(self):
        self.already_sent(7)
        result, invite_call = self.run_with()
        self.assertEqual((result["status"], result["sent"]), ("ok", 3))
        self.assertEqual(invite_call.call_count, 3)

    def test_a_full_week_stops_before_the_browser_and_leaves_the_run_due(self):
        self.already_sent(10)
        result, invite_call = self.run_with()
        self.assertEqual(result, {"status": "weekly_limit", "sent": 0, "week_sent": 10, "weekly_limit": 10})
        self.attach.assert_not_called()
        invite_call.assert_not_called()
        self.assertTrue(self.store.is_due(self.today))

    def test_unconfirmed_invitations_of_earlier_runs_fill_the_week(self):
        self.already_sent(10, outcome="unconfirmed")
        result, _ = self.run_with()
        self.assertEqual(result["status"], "weekly_limit")

    def test_force_does_not_lift_the_weekly_cap(self):
        self.already_sent(10)
        result, _ = self.run_with(force=True)
        self.assertEqual(result["status"], "weekly_limit")

    def test_unconfirmed_attempts_of_this_run_use_up_the_week(self):
        self.already_sent(7)
        result, invite_call = self.run_with(outcome="unconfirmed")
        self.assertEqual(result["sent"], 0)
        self.assertEqual(invite_call.call_count, 3)

    def test_failed_attempts_of_this_run_do_not_use_up_the_week(self):
        self.already_sent(7)
        _, invite_call = self.run_with(outcome="no_dialog")
        self.assertEqual(invite_call.call_count, 39)

    def test_invitations_older_than_a_week_do_not_count(self):
        self.already_sent(10, age=timedelta(days=8))
        result, _ = self.run_with()
        self.assertEqual(result["sent"], 10)

    def test_the_week_restarts_on_monday_not_seven_days_back(self):
        # NOW is Tuesday 2026-03-10 12:00 (+01:00): Sunday's invitations belong to the previous week.
        self.already_sent(10, age=timedelta(days=2))
        result, _ = self.run_with()
        self.assertEqual(result["sent"], 10)

    def test_monday_midnight_starts_the_week_in_local_time(self):
        from runner.scout.scout_linkedin import week_start

        def local(*parts):
            return datetime(*parts).astimezone()
        for moment in (local(2026, 3, 9, 0, 0, 1), local(2026, 3, 11, 12), local(2026, 3, 15, 23, 59)):
            start = week_start(moment)
            self.assertEqual(start.replace(tzinfo=None), datetime(2026, 3, 9))
            self.assertEqual(start.utcoffset(), local(2026, 3, 9).utcoffset())

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset to switch the zone")
    def test_a_clock_change_on_sunday_keeps_monday_midnight(self):
        from runner.scout.scout_linkedin import week_start
        saved = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Bucharest"
        time.tzset()
        try:
            # Clocks move forward on Sunday 2026-03-29: the run is at +03, that Monday was at +02.
            sunday = datetime(2026, 3, 29, 9, 0).astimezone()
            self.assertEqual(sunday.utcoffset(), timedelta(hours=3))
            start = week_start(sunday)
            self.assertEqual(start, datetime(2026, 3, 23, 0, 0, tzinfo=timezone(timedelta(hours=2))))
        finally:
            if saved is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = saved
            time.tzset()

    def hiring(self, start, count):
        return [dict(person(index), hiring=True) for index in range(start, start + count)]

    def run_avoiding_recent_notes(self, variants, **files):
        from runner.scout.candidates import note_template_of
        recent = variants[:50]
        for index, template in enumerate(recent):
            entry = dict(person(500 + index), note=template.replace("{name}", "Person"))
            self.store.record(entry, "sent", entry["note"])
        with patch.object(scout_linkedin, "collect", return_value=self.hiring(1, 10)), \
                patch.dict(os.environ, {**ISOLATED_NOTES, **files}):
            result, invite_call = self.run_with(now=datetime.now().astimezone(), weekly_limit=1000)
            notes = [call.args[2] for call in invite_call.call_args_list]
            templates = [note_template_of(note, "Person") for note in notes]
        self.assertEqual(len(notes), 10)
        self.assertEqual(len(set(templates)), 10)
        self.assertTrue(set(templates) <= set(variants))
        self.assertFalse(set(templates) & set(recent))

    def test_a_run_avoids_recent_notes_and_does_not_repeat_its_own(self):
        from runner.scout.candidates import composed_notes
        with patch.dict(os.environ, ISOLATED_NOTES):
            variants = composed_notes()
        self.run_avoiding_recent_notes(variants)

    def test_notes_in_another_language_are_also_ones_nobody_got_lately(self):
        with tempfile.TemporaryDirectory() as directory:
            recruiters, notes = Path(directory) / "recruiters.txt", Path(directory) / "notes-uk.txt"
            recruiters.write_text("notes: Ukraine uk\n", encoding="utf-8")
            variants = [f"Person, вітаю! Текст {number}." for number in range(60)]
            notes.write_text("\n".join(variants), encoding="utf-8")
            self.run_avoiding_recent_notes(variants, SERVER_RUNNER_SCOUT_RECRUITERS=str(recruiters),
                                           SERVER_RUNNER_SCOUT_NOTES_UK=str(notes))

    def test_failed_attempts_do_not_use_up_a_template(self):
        from runner.scout.candidates import composed_notes
        template = composed_notes()[0]
        entry = dict(person(600), note=template.replace("{name}", "Person"))
        self.store.record(entry, "no_dialog", entry["note"])
        self.assertEqual(self.store.recent_notes(30), [])

    def test_when_every_template_was_used_the_oldest_comes_back(self):
        from runner.scout.candidates import build_note, composed_notes, remember_note
        used = {}
        with patch.dict(os.environ, ISOLATED_NOTES):
            variants = composed_notes()
        for template in reversed(variants):
            remember_note(used, template)
        with patch.dict(os.environ, ISOLATED_NOTES):
            note = build_note({"name": "Ann"}, avoid=used)
        self.assertEqual(note, variants[-1].replace("{name}", "Ann"))

    def test_a_name_that_looks_like_the_greeting_maps_back_to_its_template(self):
        from runner.scout.candidates import composed_notes, note_template_of
        with patch.dict(os.environ, ISOLATED_NOTES):
            for template in composed_notes()[:20]:
                for name in ("Hi", "He", "Hello", "hi"):
                    self.assertEqual(note_template_of(template.replace("{name}", name), name), template)

    def test_a_dry_run_preview_does_not_repeat_a_template(self):
        from runner.scout.candidates import note_template_of
        with patch.object(scout_linkedin, "collect", return_value=self.hiring(1, 30)), \
                patch.dict(os.environ, ISOLATED_NOTES):
            result, _ = self.run_with(dry_run=True, limit=30)
        templates = [note_template_of(item["note"], item["name"]) for item in result["results"]]
        self.assertEqual(len(set(templates)), 30)

    def test_a_dry_run_ignores_the_cap(self):
        self.already_sent(10)
        result, _ = self.run_with(dry_run=True, limit=5)
        self.assertEqual((result["status"], result["sent"]), ("ok", 5))

    def test_the_week_is_rechecked_under_the_lock(self):
        def another_run_filled_the_week():
            self.already_sent(10)
            return contextlib.nullcontext()
        with patch.object(scout_linkedin, "browser_lock", side_effect=another_run_filled_the_week):
            result, invite_call = self.run_with()
        self.assertEqual(result["status"], "weekly_limit")
        invite_call.assert_not_called()

    def test_the_default_cap_stays_below_linkedins_weekly_limit_and_above_one_run(self):
        self.assertLess(WEEKLY_LIMIT, 100)
        self.assertGreater(WEEKLY_LIMIT, 30)


class WeeklyCliTest(unittest.TestCase):
    def invite_cli(self, answer, *extra):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "profile.md"
            profile.write_text("brief", encoding="utf-8")
            with patch("runner.scout.cli.run_invites", return_value=answer) as run_call, \
                    patch("runner.scout.cli.ensure_search_profile", return_value="configured"), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                code = server_runner.main(["scout", "--db", str(Path(directory) / "scout.sqlite3"), "invite",
                                           "--profile", str(profile), *extra])
        return code, run_call, out.getvalue()

    def test_a_full_week_exits_zero_and_the_option_reaches_the_run(self):
        answer = {"status": "weekly_limit", "sent": 0, "week_sent": 5, "weekly_limit": 5}
        code, run_call, out = self.invite_cli(answer, "--weekly-limit", "5")
        self.assertEqual(code, 0)
        self.assertEqual(run_call.call_args.kwargs["weekly_limit"], 5)
        self.assertIn('"weekly_limit"', out)

    def test_the_default_weekly_limit_is_the_named_constant(self):
        _, run_call, _ = self.invite_cli({"status": "ok", "sent": 0})
        self.assertEqual(run_call.call_args.kwargs["weekly_limit"], WEEKLY_LIMIT)


if __name__ == "__main__":
    unittest.main()
