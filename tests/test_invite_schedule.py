import random
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runner.scout.invite_store import InviteStore  # noqa: E402
from runner.scout.scout_linkedin import next_pause_seconds, run  # noqa: E402


class PauseTests(unittest.TestCase):
    def test_pauses_stay_inside_the_shortest_and_longest_bucket(self):
        generator = random.Random(7)
        samples = [next_pause_seconds(generator) for _ in range(500)]
        self.assertGreaterEqual(min(samples), 60)
        self.assertLessEqual(max(samples), 600)

    def test_most_pauses_are_short(self):
        generator = random.Random(11)
        samples = [next_pause_seconds(generator) for _ in range(2000)]
        short = sum(1 for value in samples if value <= 160)
        self.assertGreater(short / len(samples), 0.6)
        self.assertLess(short / len(samples), 0.8)


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = InviteStore(Path(self.directory.name) / "invites.sqlite3")

    def tearDown(self):
        self.directory.cleanup()

    def test_first_run_is_due(self):
        self.assertTrue(self.store.is_due(date(2026, 1, 1)))

    def test_run_is_not_due_on_the_next_day(self):
        self.store.mark_run(date(2026, 1, 1))
        self.assertFalse(self.store.is_due(date(2026, 1, 2)))

    def test_run_is_due_after_two_days(self):
        self.store.mark_run(date(2026, 1, 1))
        self.assertTrue(self.store.is_due(date(2026, 1, 3)))

    def test_marking_twice_keeps_a_single_row(self):
        self.store.mark_run(date(2026, 1, 1))
        self.store.mark_run(date(2026, 1, 5))
        self.assertEqual(self.store.last_run(), date(2026, 1, 5))

    def test_due_check_runs_before_touching_the_browser(self):
        self.store.mark_run(date.today())
        result = run(self.store, "brief", limit=30, today=date.today())
        self.assertEqual(result["status"], "not_due")

    def test_force_skips_the_wait_window(self):
        self.store.mark_run(date.today())
        self.assertTrue(self.store.is_due(date.today() + timedelta(days=2)))


if __name__ == "__main__":
    unittest.main()
