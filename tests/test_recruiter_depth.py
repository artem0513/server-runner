"""Recruiter search reads page 1 and one deeper page per query, moving deeper each run."""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runner.scout import scout_linkedin  # noqa: E402
from runner.scout.invite_store import InviteStore  # noqa: E402


class Page:
    """A search page: `people` says whether it shows any result card at all."""

    def __init__(self):
        self.people = True

    def evaluate(self, expression, **_):
        return self.people


class DeepPageTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = InviteStore(Path(folder.name) / "invites.sqlite3")
        self.opened = []
        self.page = Page()

    def run_collect(self, invitable_pages=(), people=True):
        self.page.people = people

        def open_search(session, query, page_number):
            self.opened.append(page_number)
            return page_number in invitable_pages
        with patch.object(scout_linkedin, "open_search", side_effect=open_search), \
                patch.object(scout_linkedin, "cards", return_value=[]), \
                contextlib.redirect_stderr(io.StringIO()):
            return scout_linkedin.collect(self.page, ["IT recruiter"], 10, pause=False, store=self.store)

    def test_page_one_and_a_deeper_page_that_moves_on_each_run(self):
        for _ in range(3):
            self.run_collect()
        self.assertEqual(self.opened, [1, 2, 1, 3, 1, 4])

    def test_the_deep_page_wraps_after_the_deepest(self):
        self.store.set_deep_page("IT recruiter", scout_linkedin.DEEPEST_PAGE)
        self.run_collect()
        self.run_collect()
        self.assertEqual(self.opened, [1, scout_linkedin.DEEPEST_PAGE, 1, scout_linkedin.FIRST_DEEP_PAGE])

    def test_the_end_of_the_results_starts_again_at_page_two(self):
        self.store.set_deep_page("IT recruiter", 6)
        self.run_collect(people=False)
        self.assertEqual(self.store.deep_page("IT recruiter", 0), scout_linkedin.FIRST_DEEP_PAGE)

    def test_a_page_of_invitable_people_also_moves_the_deep_page_on(self):
        self.run_collect(invitable_pages=(1, 2))
        self.assertEqual(self.store.deep_page("IT recruiter", 0), 3)

    def test_a_run_whose_pages_all_lack_an_invite_link_is_saved_once(self):
        captured = []

        class Recorder:
            def capture(self, session, reason):
                captured.append(reason)
        with patch.object(scout_linkedin, "open_search", return_value=False), \
                contextlib.redirect_stderr(io.StringIO()):
            scout_linkedin.collect(self.page, ["IT recruiter", "tech recruiter"], 10, pause=False,
                                   recorder=Recorder(), store=self.store)
        # Four pages with people and no Invite link: one capture, under its own reason.
        self.assertEqual(captured, ["search-no-invite-links"])
        captured.clear()
        self.page.people = False
        with patch.object(scout_linkedin, "open_search", return_value=False), \
                contextlib.redirect_stderr(io.StringIO()):
            scout_linkedin.collect(self.page, ["IT recruiter"], 10, pause=False, recorder=Recorder(), store=self.store)
        self.assertEqual(captured, ["search-no-results"] * 2)
        captured.clear()
        with patch.object(scout_linkedin, "open_search", return_value=True), \
                patch.object(scout_linkedin, "cards", return_value=[]), \
                contextlib.redirect_stderr(io.StringIO()):
            scout_linkedin.collect(self.page, ["IT recruiter"], 10, pause=False, recorder=Recorder(), store=self.store)
        self.assertEqual(captured, ["search-no-invite-links"])

    def test_a_dry_run_reads_the_deep_page_but_does_not_move_it(self):
        self.store.set_deep_page("IT recruiter", 5)
        with patch.object(scout_linkedin, "open_search", side_effect=lambda s, q, n: self.opened.append(n)), \
                contextlib.redirect_stderr(io.StringIO()):
            scout_linkedin.collect(self.page, ["IT recruiter"], 10, pause=False, store=self.store, advance=False)
        self.assertEqual(self.opened, [1, 5])
        self.assertEqual(self.store.deep_page("IT recruiter", 0), 5)

    def test_a_browser_error_on_the_deep_page_leaves_it_where_it_was(self):
        self.store.set_deep_page("IT recruiter", 4)

        def open_search(session, query, page_number):
            if page_number == 4:
                raise scout_linkedin.cdp.BrowserError("gone")
            return False
        with patch.object(scout_linkedin, "open_search", side_effect=open_search), \
                contextlib.redirect_stderr(io.StringIO()):
            scout_linkedin.collect(self.page, ["IT recruiter"], 10, pause=False, store=self.store)
        self.assertEqual(self.store.deep_page("IT recruiter", 0), 4)

    def test_a_browser_that_fails_before_anyone_is_found_fails_the_run(self):
        with patch.object(scout_linkedin, "open_search", side_effect=scout_linkedin.cdp.BrowserError("gone")) as opened, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(scout_linkedin.cdp.BrowserError):
            scout_linkedin.collect(self.page, ["IT recruiter", "tech recruiter"], 10, pause=False, store=self.store)
        self.assertEqual(opened.call_count, 2)

    def test_without_a_store_the_old_two_pages_are_read(self):
        with patch.object(scout_linkedin, "open_search", side_effect=lambda s, q, n: self.opened.append(n)), \
                contextlib.redirect_stderr(io.StringIO()):
            scout_linkedin.collect(self.page, ["IT recruiter"], 10, pause=False)
        self.assertEqual(self.opened, [1, 2])


if __name__ == "__main__":
    unittest.main()
