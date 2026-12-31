"""The invitation flow end to end against a scripted browser session (no LinkedIn)."""

import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server_runner  # noqa: E402
from runner.browser import cdp  # noqa: E402
from runner.scout import scout_linkedin  # noqa: E402
from runner.scout.invite_store import InviteStore  # noqa: E402
from runner.scout.scout_linkedin import invite, run  # noqa: E402

DIALOG = "Add a note to your invitation"
LIMIT = "You've reached the weekly invitation limit"
SIGN_IN_URL = "https://www.linkedin.com/login?session_redirect=%2Fpreload%2Fsearch-custom-invite"
CHECKPOINT_URL = "https://www.linkedin.com/checkpoint/challenge/AgE"
PROFILE_URL = "https://www.linkedin.com/preload/search-custom-invite/?vanityName=someone"


class ScriptedPage:
    """A LinkedIn page as the invite code sees it: URL, visible texts and clickable labels."""

    def __init__(self, after_send=(), url=PROFILE_URL, dialog=True):
        self.url = url
        self.texts = {DIALOG} if dialog else set()
        self.after_send = after_send
        self.clicks = []

    # --- the cdp.Session surface the invite flow uses ---------------------
    def navigate(self, url, timeout=90.0):
        self.navigated = url

    def evaluate(self, expression, **_):
        if "location.href" in expression:
            return self.url
        return None

    def deep_contains(self, text):
        return any(text in shown for shown in self.texts)

    def dom_click_text(self, text, **_):
        self.clicks.append(text)
        if text.startswith("Send"):
            self.texts.discard(DIALOG)
            for change in self.after_send:
                change(self)
        return True

    def find_node_by_name(self, name):
        return None

    def set_value(self, node, value):
        return True


def show(text):
    return lambda page: page.texts.add(text)


def go(url):
    return lambda page: setattr(page, "url", url)


def person(index):
    return {"profile_url": f"https://www.linkedin.com/in/person-{index}", "slug": f"person-{index}",
            "name": f"Person {index}", "tier": 1, "stack": 1, "headline": "Recruiter", "location": "Kyiv",
            "hiring": False}


class FakeBrowser:
    """attach() result for run(): every invite goes through the scripted invite outcomes."""

    def call(self, *args, **kwargs):
        return {}

    def close(self):
        self.closed = True


class InviteOutcomeTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(scout_linkedin.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_closed_dialog_with_nothing_else_is_sent(self):
        self.assertEqual(invite(ScriptedPage(), "someone"), "sent")

    def test_a_limit_window_after_send_is_not_sent(self):
        self.assertEqual(invite(ScriptedPage(after_send=[show(LIMIT)]), "someone"), "limit_reached")

    def test_a_sign_in_page_after_send_is_blocked_not_sent(self):
        self.assertEqual(invite(ScriptedPage(after_send=[go(SIGN_IN_URL)]), "someone"), "blocked")

    def test_a_security_check_after_send_is_blocked_not_sent(self):
        self.assertEqual(invite(ScriptedPage(after_send=[go(CHECKPOINT_URL)]), "someone"), "blocked")

    def test_a_signed_out_session_is_blocked_before_any_click(self):
        page = ScriptedPage(url=SIGN_IN_URL, dialog=False)
        self.assertEqual(invite(page, "someone"), "blocked")
        self.assertEqual(page.clicks, [])

    def test_a_dialog_that_stays_open_is_unconfirmed(self):
        page = ScriptedPage(after_send=[show(DIALOG)])
        self.assertEqual(invite(page, "someone"), "unconfirmed")


class RunAccountingTest(unittest.TestCase):
    """A run that sent anything counts as the run, whatever ends it."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = InviteStore(Path(self.directory.name) / "invites.sqlite3")
        self.today = date(2026, 3, 10)
        for target, value in ((scout_linkedin.cdp, "attach"), (scout_linkedin.time, "sleep")):
            patcher = patch.object(target, value, return_value=FakeBrowser()) if value == "attach" \
                else patch.object(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(scout_linkedin, "collect", return_value=[person(1), person(2), person(3)])
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(scout_linkedin, "browser_lock", return_value=contextlib.nullcontext())
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_with(self, outcomes):
        def scripted(session, slug, note=""):
            outcome = outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        # The run reports browser problems on stderr; keep them out of the verbose test log.
        with patch.object(scout_linkedin, "invite", side_effect=scripted), \
                contextlib.redirect_stderr(io.StringIO()):
            return run(self.store, "brief", limit=30, pause=False, today=self.today)

    def test_a_limit_after_sends_still_counts_the_run(self):
        result = self.run_with(["sent", "limit_reached"])
        self.assertEqual((result["status"], result["sent"]), ("limit_reached", 1))
        self.assertFalse(self.store.is_due(self.today))

    def test_a_browser_error_after_sends_still_counts_the_run(self):
        result = self.run_with(["sent", cdp.BrowserError("gone")])
        self.assertEqual((result["status"], result["sent"]), ("browser_error", 1))
        self.assertFalse(self.store.is_due(self.today))

    def test_a_crash_after_a_send_leaves_the_run_counted_for_the_restart(self):
        with self.assertRaises(RuntimeError):
            self.run_with(["sent", RuntimeError("process died")])
        self.assertFalse(self.store.is_due(self.today))
        self.assertEqual(self.run_with([])["status"], "not_due")

    def test_a_search_that_found_nobody_is_not_reported_as_ok(self):
        with patch.object(scout_linkedin, "collect", return_value=[]):
            result = self.run_with([])
        self.assertEqual((result["status"], result["sent"]), ("no_candidates", 0))
        self.assertTrue(self.store.is_due(self.today))

    def test_a_search_that_found_only_people_already_invited_is_ok(self):
        for known in (person(1), person(2), person(3)):
            self.store.record(known, "sent", "")
        self.assertEqual(self.run_with([])["status"], "ok")

    def test_a_run_that_sent_nothing_stays_due(self):
        result = self.run_with(["no_dialog", "no_dialog", "no_dialog"])
        self.assertEqual(result["sent"], 0)
        self.assertTrue(self.store.is_due(self.today))

    def test_a_blocked_session_stops_the_run_and_is_retried_later(self):
        result = self.run_with(["blocked", "sent"])
        self.assertEqual((result["status"], result["sent"]), ("blocked", 0))
        self.assertTrue(self.store.is_due(self.today))
        self.assertNotIn(person(1)["profile_url"], self.store.attempted())

    def test_a_limit_window_is_not_recorded_as_a_delivered_invitation(self):
        self.run_with(["limit_reached"])
        self.assertNotIn(person(1)["profile_url"], self.store.attempted())


class SearchPhaseTest(unittest.TestCase):
    """A signed-out or challenged session found during the search, through the real collect/open_search."""

    class SignedOutBrowser(FakeBrowser):
        def __init__(self, landing):
            self.landing = landing
            self.navigations = []
            self.url = "about:blank"

        def navigate(self, url, timeout=90.0):
            self.navigations.append(url)
            self.url = self.landing

        def evaluate(self, expression, **_):
            return self.url if "location.href" in expression else None

        def wait_for(self, *args, **kwargs):
            raise AssertionError("a blocked page must not be polled for results")

        def _landed(self):
            self.url = self.landing
            return self

    def setUp(self):
        patcher = patch.object(scout_linkedin, "search_queries", return_value=["recruiter"])
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_signed_out(self, landing):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = InviteStore(Path(directory.name) / "invites.sqlite3")
        browser = self.SignedOutBrowser(landing)
        with patch.object(scout_linkedin.cdp, "attach", return_value=browser), \
                patch.object(scout_linkedin, "browser_lock", return_value=contextlib.nullcontext()), \
                patch.object(scout_linkedin, "invite") as invite_call, \
                patch.object(scout_linkedin.time, "sleep"), \
                contextlib.redirect_stderr(io.StringIO()):
            result = run(store, "brief", limit=30, today=date(2026, 3, 10))
        return result, browser, invite_call, store

    def test_a_sign_in_page_on_the_first_search_stops_the_run_as_blocked(self):
        for landing in (SIGN_IN_URL, CHECKPOINT_URL, "https://www.linkedin.com/authwall?trk=x"):
            with self.subTest(landing=landing):
                result, browser, invite_call, store = self.run_signed_out(landing)
                self.assertEqual((result["status"], result["sent"]), ("blocked", 0))
                self.assertEqual(len(browser.navigations), 1)
                invite_call.assert_not_called()
                self.assertTrue(store.is_due(date(2026, 3, 10)))

    def test_the_cli_turns_a_search_phase_block_into_the_blocked_exit_code(self):
        browser = self.SignedOutBrowser(SIGN_IN_URL)
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "profile.md"
            profile.write_text("brief", encoding="utf-8")
            argv = ["scout", "--db", str(Path(directory) / "scout.sqlite3"), "invite", "--profile", str(profile)]
            with patch.object(scout_linkedin.cdp, "attach", return_value=browser), \
                    patch.object(scout_linkedin, "browser_lock", return_value=contextlib.nullcontext()), \
                    patch("runner.scout.cli.ensure_search_profile", return_value="configured"), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(server_runner.main(argv), scout_linkedin.BLOCKED_EXIT)

    def test_an_ordinary_linkedin_page_is_not_blocked(self):
        for url in ("https://www.linkedin.com/search/results/people/?keywords=login",
                    "https://www.linkedin.com/in/login-expert/", "https://www.linkedin.com/feed/",
                    "https://www.linkedin.com/loginhelp-articles/"):
            with self.subTest(url=url):
                self.assertFalse(scout_linkedin.session_blocked(self.SignedOutBrowser(url)._landed()))


class BlockedExitTest(unittest.TestCase):
    def test_a_blocked_run_exits_with_the_code_systemd_does_not_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "profile.md"
            profile.write_text("brief", encoding="utf-8")
            argv = ["scout", "--db", str(Path(directory) / "scout.sqlite3"), "invite", "--profile", str(profile)]
            for status in ("blocked", "no_candidates"):
                stopped = {"status": status, "sent": 0, "results": []}
                with self.subTest(status=status), \
                        patch("runner.scout.cli.run_invites", return_value=stopped), \
                        patch("runner.scout.cli.ensure_search_profile", return_value="configured"), \
                        contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(server_runner.main(argv), scout_linkedin.BLOCKED_EXIT)
                    self.assertIn(f'"{status}"', output.getvalue())
        unit = (ROOT / "deploy" / "systemd" / "server-runner-invite.service").read_text(encoding="utf-8")
        self.assertIn(f"RestartPreventExitStatus={scout_linkedin.BLOCKED_EXIT}", unit)


class BrowserLockTest(unittest.TestCase):
    """Every invite run, --force and --dry-run included, holds the browser lock the other jobs use."""

    HOLDER = textwrap.dedent("""
        import sys, time
        sys.path.insert(0, sys.argv[1])
        from runner.browser.lock import browser_lock
        with browser_lock(sys.argv[2], timeout=5):
            print("held", flush=True)
            time.sleep(float(sys.argv[3]))
    """)

    def test_a_second_holder_waits_and_then_gives_up(self):
        from runner.browser.lock import BrowserBusy, browser_lock

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "browser.lock"
            holder = subprocess.Popen([sys.executable, "-c", self.HOLDER, str(ROOT), str(path), "3"],
                                      stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "held")
                with self.assertRaises(BrowserBusy):
                    with browser_lock(path, timeout=0.5, interval=0.1):
                        pass
            finally:
                holder.wait(10)
                holder.stdout.close()
            with browser_lock(path, timeout=1, interval=0.1):
                pass

    def test_a_run_that_waited_for_the_lock_rechecks_the_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            store = InviteStore(Path(directory) / "invites.sqlite3")
            today = date(2026, 3, 10)

            @contextlib.contextmanager
            def lock_after_another_run(*args, **kwargs):
                store.mark_run(today)  # the run that held the lock sent its batch meanwhile
                yield

            with patch.object(scout_linkedin, "browser_lock", lock_after_another_run), \
                    patch.object(scout_linkedin.cdp, "attach", return_value=FakeBrowser()) as attach, \
                    patch.object(scout_linkedin, "collect", return_value=[person(1)]), \
                    patch.object(scout_linkedin, "invite", return_value="sent") as invite_call, \
                    patch.object(scout_linkedin.time, "sleep"):
                result = run(store, "brief", limit=30, today=today)
        self.assertEqual(result["status"], "not_due")
        attach.assert_not_called()
        invite_call.assert_not_called()

    def test_a_flock1_holder_excludes_the_code_lock_where_flock_exists(self):
        # On Linux the competing holder is flock(1), exactly as in the units.
        from runner.browser.lock import BrowserBusy, browser_lock

        flock = shutil.which("flock")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "browser.lock"
            if flock:
                command = [flock, "-x", str(path), "-c", "echo held; sleep 3"]
            else:
                command = [sys.executable, "-c", self.HOLDER, str(ROOT), str(path), "3"]
            holder = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "held")
                with self.assertRaises(BrowserBusy):
                    with browser_lock(path, timeout=0.5, interval=0.1):
                        pass
            finally:
                holder.wait(10)
                holder.stdout.close()
            with browser_lock(path, timeout=1, interval=0.1):
                pass
        if sys.platform != "win32":
            self.assertIsNotNone(flock, "flock(1) is required on Linux, the units depend on it")

    def test_the_linux_branch_uses_a_nonblocking_exclusive_flock_on_a_read_only_descriptor(self):
        # The Linux branch is loaded with a recording fcntl on any OS; the host run covers real flock(1).
        import os
        import types

        held = {"busy_polls": 2}
        calls = []

        def flock(descriptor, operation):
            calls.append(operation)
            if operation == fake.LOCK_EX | fake.LOCK_NB and held["busy_polls"]:
                held["busy_polls"] -= 1
                raise BlockingIOError("held by flock(1)")

        fake = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=flock)
        opened = []
        real_open = os.open

        def recording_open(path, flags, mode=0o777):
            opened.append(flags)
            return real_open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), mode)

        # A separate module object from the same file: the real runner.browser.lock is never touched.
        import importlib.util
        source = ROOT / "runner" / "browser" / "lock.py"
        spec = importlib.util.spec_from_file_location("linux_lock_under_test", source)
        linux_lock = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"fcntl": fake}), patch.object(sys, "platform", "linux"):
            spec.loader.exec_module(linux_lock)
        self.assertIs(linux_lock.fcntl, fake)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(linux_lock.os, "open", recording_open), \
                patch.object(linux_lock.time, "sleep"):
            with linux_lock.browser_lock(Path(directory) / "browser.lock", timeout=30, interval=0.1):
                self.assertEqual(calls, [fake.LOCK_EX | fake.LOCK_NB] * 3)
            held["busy_polls"] = 10**6
            clock = iter([0.0, 1.0, 99.0])
            with patch.object(linux_lock.time, "monotonic", lambda: next(clock)):
                with self.assertRaises(linux_lock.BrowserBusy):
                    with linux_lock.browser_lock(Path(directory) / "browser.lock", timeout=5):
                        pass
        import runner.browser.lock as real_lock
        self.assertIsNot(getattr(real_lock, "fcntl", None), fake)
        self.assertEqual(calls[3], fake.LOCK_UN)
        self.assertTrue(all(flags & os.O_CREAT for flags in opened))
        self.assertFalse(any(flags & (os.O_WRONLY | os.O_RDWR) for flags in opened))

    def test_run_takes_the_lock_even_when_forced(self):
        with tempfile.TemporaryDirectory() as directory:
            store = InviteStore(Path(directory) / "invites.sqlite3")
            taken = []

            @contextlib.contextmanager
            def recording_lock(*args, **kwargs):
                taken.append(True)
                yield

            with patch.object(scout_linkedin, "browser_lock", recording_lock), \
                    patch.object(scout_linkedin.cdp, "attach", return_value=FakeBrowser()), \
                    patch.object(scout_linkedin, "collect", return_value=[]):
                run(store, "brief", limit=1, force=True, today=date(2026, 3, 10))
                run(store, "brief", limit=1, dry_run=True, today=date(2026, 3, 10))
        self.assertEqual(taken, [True, True])

    def test_the_units_tidy_tabs_inside_the_lock_and_leave_the_invite_lock_to_the_code(self):
        units = ROOT / "deploy" / "systemd"
        invite_unit = (units / "server-runner-invite.service").read_text(encoding="utf-8")
        post_unit = (units / "server-runner-post.service").read_text(encoding="utf-8")
        tidy = [line for line in invite_unit.splitlines() if "tidy-tabs" in line]
        self.assertEqual(len(tidy), 1)
        self.assertIn("/usr/bin/flock -w 1800 /run/lock/linkedin-browser.lock", tidy[0])
        # Publishing tidies the tabs in code, under the lock it waits for (runner/poster/poster.py).
        self.assertFalse([line for line in post_unit.splitlines() if line.startswith("ExecStartPre=") and "tidy-tabs" in line])
        start = [line for line in invite_unit.splitlines() if line.startswith("ExecStart=")]
        self.assertEqual(len(start), 1)
        self.assertNotIn("flock", start[0])


if __name__ == "__main__":
    unittest.main()
