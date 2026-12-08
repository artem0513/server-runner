"""Saved pages for failed LinkedIn steps, and the single place that knows LinkedIn's selectors."""

import contextlib
import io
import os
import re
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runner.browser import linkedin_page  # noqa: E402
from runner.browser.diagnostics import Recorder  # noqa: E402
from runner.scout import scout_linkedin  # noqa: E402
from runner.scout.invite_store import InviteStore  # noqa: E402


class PageSession:
    def __init__(self, url="https://example.invalid/page", fail=()):
        self.url = url
        self.fail = set(fail)

    def evaluate(self, expression, **_):
        if "location.href" in expression:
            if "url" in self.fail:
                raise OSError("gone")
            return self.url
        if "html" in self.fail:
            raise OSError("no document")
        return "<html><body>saved page</body></html>"

    def screenshot(self, path):
        if "png" in self.fail:
            raise OSError("no screenshot")
        Path(path).write_bytes(b"\x89PNG")

    def call(self, *args, **kwargs):
        return {}

    def close(self):
        pass


class RecorderTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name) / "diagnostics"
        stderr = contextlib.redirect_stderr(io.StringIO())
        self.log = stderr.__enter__()
        self.addCleanup(stderr.__exit__, None, None, None)

    def test_a_capture_saves_the_screenshot_the_html_and_the_url(self):
        stem = Recorder("invite", self.directory).capture(PageSession(), "no_dialog")
        self.assertEqual(stem.with_suffix(".html").read_text(encoding="utf-8"), "<html><body>saved page</body></html>")
        self.assertEqual(stem.with_suffix(".txt").read_text(encoding="utf-8"), "no_dialog\nhttps://example.invalid/page\n")
        self.assertEqual(stem.with_suffix(".png").read_bytes(), b"\x89PNG")
        self.assertTrue(stem.name.endswith("invite-no_dialog"))

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_the_directory_is_private(self):
        Recorder("invite", self.directory).capture(PageSession(), "no_dialog")
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)

    def test_one_run_saves_at_most_its_quota(self):
        recorder = Recorder("invite", self.directory, per_run=2)
        stems = [recorder.capture(PageSession(), "no_dialog") for _ in range(4)]
        self.assertEqual(sum(stem is not None for stem in stems), 2)
        self.assertEqual(len(list(self.directory.glob("*.txt"))), 2)

    def test_only_the_newest_captures_are_kept(self):
        self.directory.mkdir()
        for index in range(5):
            for suffix in (".png", ".html", ".txt"):
                (self.directory / f"20260101-00000{index}-1-1-old{suffix}").write_text("x", encoding="utf-8")
        (self.directory / "notes.md").write_text("keep me", encoding="utf-8")
        Recorder("invite", self.directory, keep=3).capture(PageSession(), "no_dialog")
        stems = sorted({path.stem for path in self.directory.glob("*.txt")})
        self.assertEqual(len(stems), 3)
        self.assertNotIn("20260101-000000-1-1-old", stems)
        self.assertNotIn("20260101-000002-1-1-old", stems)
        self.assertTrue(any(stem.endswith("invite-no_dialog") for stem in stems))
        self.assertTrue((self.directory / "notes.md").exists())
        self.assertFalse((self.directory / "20260101-000000-1-1-old.png").exists())

    def test_a_broken_page_still_leaves_what_could_be_saved(self):
        stem = Recorder("publish", self.directory).capture(PageSession(fail=("png",)), "publish-failed")
        self.assertTrue(stem.with_suffix(".html").exists())
        self.assertFalse(stem.with_suffix(".png").exists())
        self.assertIn("no screenshot", self.log.getvalue())

    def test_a_browser_that_does_not_answer_is_not_asked_again(self):
        session = PageSession(fail=("url",))
        calls = []
        original = session.evaluate
        session.evaluate = lambda expression, **kw: calls.append(expression) or original(expression, **kw)
        session.screenshot = lambda path: calls.append("screenshot")
        stem = Recorder("publish", self.directory).capture(session, "publish-failed")
        self.assertEqual(stem.with_suffix(".txt").read_text(encoding="utf-8"), "publish-failed\n\n")
        self.assertEqual(calls, ["location.href"])
        self.assertIn("browser not answering", self.log.getvalue())

    def test_an_unusable_directory_never_raises(self):
        blocker = self.directory.parent / "file"
        blocker.write_text("x", encoding="utf-8")
        self.assertIsNone(Recorder("invite", blocker / "sub").capture(PageSession(), "no_dialog"))

    def test_reasons_become_safe_file_names(self):
        stem = Recorder("Invite", self.directory).capture(PageSession(), "../../etc/passwd x")
        self.assertEqual(stem.parent, self.directory)
        self.assertRegex(stem.name, r"invite-etc-passwd-x$")


def person(index):
    return {"profile_url": f"https://www.linkedin.com/in/diag-{index}", "slug": f"diag-{index}",
            "name": f"Person {index}", "tier": 1, "stack": 1, "headline": "Recruiter", "location": "Kyiv",
            "hiring": False}


class InviteCaptureTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = InviteStore(Path(directory.name) / "invites.sqlite3")
        self.diagnostics = Path(directory.name) / "diagnostics"
        for target, name, value in (
            (scout_linkedin.cdp, "attach", PageSession),
            (scout_linkedin, "browser_lock", contextlib.nullcontext),
            (scout_linkedin.time, "sleep", lambda seconds: None),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_with(self, outcomes, people=None):
        outcomes = list(outcomes)
        found = people if people is not None else [person(i) for i in range(len(outcomes))]
        with patch.object(scout_linkedin, "collect", return_value=found), \
                patch.object(scout_linkedin, "invite", side_effect=lambda *a, **k: outcomes.pop(0)), \
                contextlib.redirect_stderr(io.StringIO()):
            return scout_linkedin.run(self.store, "brief", limit=30, pause=False, today=date(2026, 3, 10))

    def reasons(self):
        if not self.diagnostics.exists():
            return []
        return sorted(path.read_text(encoding="utf-8").split("\n")[0] for path in self.diagnostics.glob("*.txt"))

    def test_pages_of_suspicious_outcomes_are_saved_next_to_the_invite_store(self):
        self.run_with(["sent", "no_dialog", "no_send_button", "unconfirmed", "sent"])
        self.assertEqual(self.reasons(), ["no_dialog", "no_send_button", "unconfirmed"])

    def test_a_clean_run_saves_nothing(self):
        self.run_with(["sent", "sent"])
        self.assertEqual(self.reasons(), [])

    def test_a_run_full_of_failures_saves_a_bounded_number(self):
        self.run_with(["no_dialog"] * 12)
        self.assertEqual(len(self.reasons()), 5)

    def test_empty_search_pages_do_not_use_up_the_invite_captures(self):
        def collect_with_empty_pages(session, queries, wanted, *, pause=True, recorder=None, store=None, advance=True):
            for _ in range(6):
                recorder.capture(session, "search-no-results")
            return [person(i) for i in range(8)]
        outcomes = ["no_dialog"] * 8
        with patch.object(scout_linkedin, "collect", side_effect=collect_with_empty_pages), \
                patch.object(scout_linkedin, "invite", side_effect=lambda *a, **k: outcomes.pop(0)), \
                contextlib.redirect_stderr(io.StringIO()):
            scout_linkedin.run(self.store, "brief", limit=30, pause=False, today=date(2026, 3, 10))
        reasons = self.reasons()
        self.assertEqual(reasons.count("search-no-results"), scout_linkedin.SEARCH_CAPTURES)
        self.assertEqual(reasons.count("no_dialog"), 5)

    def test_a_search_page_without_results_is_saved(self):
        session = PageSession()
        with patch.object(scout_linkedin, "open_search", return_value=False), \
                contextlib.redirect_stderr(io.StringIO()):
            found = scout_linkedin.collect(session, ["query"], 10, pause=False,
                                           recorder=Recorder("invite", self.diagnostics))
        self.assertEqual(found, [])
        self.assertEqual(self.reasons(), ["search-no-results"] * scout_linkedin.PAGES_PER_QUERY)


class SelectorHomeTest(unittest.TestCase):
    """LinkedIn addresses, selectors and labels live in runner/browser/linkedin_page.py only."""

    BROWSER_CODE = ("runner/browser/linkedin_ui.py", "runner/browser/tidy_tabs.py", "runner/browser/cdp.py",
                    "runner/scout/scout_linkedin.py", "runner/scout/candidates.py", "runner/poster/poster.py",
                    "runner/browser/linkedin_engage.py", "runner/poster/engage.py")
    PATTERNS = (r"https://www\.linkedin\.com", r"aria-label\^=", r"data-testid=", r"\.ProseMirror",
                r"""['"](?:Post|Next|Send|Media|Add a note|Send without a note|Alternative text)['"]""",
                r"placeholder\*=", r"""['"]invitation limit""", r"Add a note to your invitation",
                r"/analytics/post-summary", r"vanityName", r"•", r"1st\|2nd", r"linkedin\.com", r"custom-message")

    def test_no_linkedin_page_detail_is_written_outside_the_page_module(self):
        offences = []
        for relative in self.BROWSER_CODE:
            for number, line in enumerate((ROOT / relative).read_text(encoding="utf-8").splitlines(), 1):
                for pattern in self.PATTERNS:
                    if re.search(pattern, line):
                        offences.append(f"{relative}:{number}: {line.strip()}")
        self.assertEqual(offences, [])

    def test_the_page_module_holds_the_values_the_jobs_use(self):
        self.assertIn("{keywords}", linkedin_page.SEARCH_URL)
        self.assertIn("{vanity}", linkedin_page.PRELOAD_URL)
        self.assertTrue(linkedin_page.COMPOSER_EDITOR.startswith(linkedin_page.COMPOSER_DIALOG))
        self.assertEqual(linkedin_page.PROFILE_URL.format(slug="someone"), "https://www.linkedin.com/in/someone")


if __name__ == "__main__":
    unittest.main()
