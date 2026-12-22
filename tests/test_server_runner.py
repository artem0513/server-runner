import contextlib
import importlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server_runner  # noqa: E402

UNIT_DIR = ROOT / "deploy" / "systemd"
MIGRATION = ROOT / "deploy" / "migrate-from-recruiter-scout.sh"
BROWSER_LOCK = "/run/lock/linkedin-browser.lock"
# systemd credential name and the file both jobs share since the migration checks the keys are identical.
SHARED_KEY_CREDENTIAL = ("deepseek-api-key", "/etc/server-runner/deepseek-api-key")
OLD_NAMES = re.compile(r"RECRUITER_SCOUT|/etc/recruiter-scout|recruiter_scout\.py")


def unit_values(path: Path) -> dict[str, list[str]]:
    """Every key of a systemd unit with all its values; systemd allows repeated keys."""
    values: dict[str, list[str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith(("#", "[")):
            key, value = line.split("=", 1)
            values.setdefault(key.strip(), []).append(value.strip())
    return values


class DispatchTest(unittest.TestCase):
    def dispatch(self, argv, result=None):
        module = types.SimpleNamespace(main=lambda rest: calls.append(rest) or result)
        calls = []
        with patch.object(server_runner, "import_module", return_value=module) as loader:
            code = server_runner.main(argv)
        return code, loader.call_args.args[0], calls

    def test_each_command_reaches_its_module_with_the_remaining_arguments(self):
        cases = {
            ("post", "publish", "--dry-run"): "runner.poster.poster",
            ("post", "metrics"): "runner.poster.poster",
            ("post", "insights"): "runner.poster.poster",
            ("post", "status"): "runner.poster.poster",
            ("tidy-tabs",): "runner.browser.tidy_tabs",
            ("scout", "list"): "runner.scout.cli",
        }
        for argv, module_name in cases.items():
            with self.subTest(argv=argv):
                code, loaded, calls = self.dispatch(list(argv))
                self.assertEqual(code, 0)
                self.assertEqual(loaded, module_name)
                self.assertEqual(calls, [list(argv[1:])])

    def test_exit_code_of_the_job_is_returned(self):
        code, _, _ = self.dispatch(["tidy-tabs"], result=3)
        self.assertEqual(code, 3)

    def test_unknown_or_missing_command_prints_usage_and_fails(self):
        for argv in ([], ["invite"], ["recruiter_scout"]):
            with self.subTest(argv=argv):
                with contextlib.redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(server_runner.main(argv), server_runner.USAGE_EXIT)
                self.assertIn("scout", error.getvalue())

    def test_help_lists_every_command(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(server_runner.main(["--help"]), 0)
        for command in server_runner.COMMANDS:
            self.assertIn(command, output.getvalue())


class PosterImportTest(unittest.TestCase):
    def test_poster_and_browser_modules_import_through_the_package(self):
        stubs = {}
        if importlib.util.find_spec("requests") is None:
            stubs["requests"] = types.ModuleType("requests")
        if importlib.util.find_spec("PIL") is None:
            pil = types.ModuleType("PIL")
            pil.Image = types.ModuleType("PIL.Image")
            stubs.update({"PIL": pil, "PIL.Image": pil.Image})
        names = ("runner.poster.poster", "runner.browser.tidy_tabs", "runner.browser.linkedin_ui")
        with patch.dict(sys.modules, stubs):
            for name in names:
                sys.modules.pop(name, None)
            modules = [importlib.import_module(name) for name in names]
            for name in names:
                sys.modules.pop(name, None)
        poster, tidy_tabs, _ = modules
        self.assertTrue(callable(poster.main))
        self.assertTrue(callable(tidy_tabs.main))
        self.assertEqual(str(poster.CONFIG_DIR).replace("\\", "/"), "/etc/server-runner")


class RealEntryPointTest(unittest.TestCase):
    """The real poster and tidy-tabs main(argv) run through server_runner.main, no stubbed dispatch."""

    def poster_stubs(self):
        stubs = {}
        if importlib.util.find_spec("requests") is None:
            stubs["requests"] = types.ModuleType("requests")
        if importlib.util.find_spec("PIL") is None:
            pil = types.ModuleType("PIL")
            pil.Image = types.ModuleType("PIL.Image")
            stubs.update({"PIL": pil, "PIL.Image": pil.Image})
        return stubs

    def test_post_status_runs_the_real_poster_with_the_remaining_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            environment = {"POSTER_DATA": directory, "POSTER_CONFIG": directory}
            with patch.dict(sys.modules, self.poster_stubs()), patch.dict(os.environ, environment):
                sys.modules.pop("runner.poster.poster", None)
                try:
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        code = server_runner.main(["post", "status"])
                finally:
                    sys.modules.pop("runner.poster.poster", None)
            report = json.loads(output.getvalue())
            self.assertEqual(code, 0)
            self.assertEqual(report["posts"], [])
            self.assertIn("stats", report)
            self.assertTrue((Path(directory) / "posts.sqlite3").exists())

    def test_post_rejects_an_unknown_subcommand_through_its_own_parser(self):
        with tempfile.TemporaryDirectory() as directory:
            environment = {"POSTER_DATA": directory, "POSTER_CONFIG": directory}
            with patch.dict(sys.modules, self.poster_stubs()), patch.dict(os.environ, environment):
                sys.modules.pop("runner.poster.poster", None)
                try:
                    with contextlib.redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as stop:
                        server_runner.main(["post", "unknown"])
                finally:
                    sys.modules.pop("runner.poster.poster", None)
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("server_runner.py post", error.getvalue())

    def test_tidy_tabs_without_a_browser_reports_it_and_succeeds(self):
        # The module server_runner will dispatch to; other tests may have reloaded it.
        tidy_tabs = importlib.import_module("runner.browser.tidy_tabs")

        unreachable = urllib.error.URLError("connection refused")
        with patch.object(tidy_tabs.urllib.request, "urlopen", side_effect=unreachable), \
                patch.object(tidy_tabs, "BROWSER_WAIT_SECONDS", 0), \
                contextlib.redirect_stderr(io.StringIO()) as error:
            code = server_runner.main(["tidy-tabs"])
        self.assertEqual(code, 0)
        self.assertIn("browser is not reachable", error.getvalue())


class LeftoverNamesTest(unittest.TestCase):
    def test_no_old_variable_or_config_path_outside_the_migration(self):
        allowed = {MIGRATION, ROOT / "README.md"}
        leftovers = []
        for path in [ROOT / "server_runner.py", *(ROOT / "runner").rglob("*.py"),
                     *(ROOT / "deploy").rglob("*"), *(ROOT / "tests").glob("*.py"), ROOT / "README.md"]:
            if not path.is_file() or path == Path(__file__).resolve() or path in allowed:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if OLD_NAMES.search(line):
                    leftovers.append(f"{path.relative_to(ROOT)}:{number}")
        self.assertEqual(leftovers, [])

    def test_readme_names_old_paths_only_in_its_migration_section(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        before_migration = text.split("## Migration", 1)[0]
        self.assertIn("## Migration", text)
        self.assertIsNone(OLD_NAMES.search(before_migration))


class ScoutConfigDefaultsTest(unittest.TestCase):
    """Without variables the scout reads exactly the files the migration installs."""

    VARIABLES = ("SERVER_RUNNER_SCOUT_EXCLUSIONS", "SERVER_RUNNER_SCOUT_QUERIES",
                 "SERVER_RUNNER_SCOUT_STACK", "SERVER_RUNNER_SCOUT_NOTES")

    def test_server_config_directory_matches_the_migration_target(self):
        from runner.scout import candidates

        self.assertEqual(candidates.CONFIG_DIR, Path("/etc/server-runner/scout"))
        self.assertIn('SCOUT_CONFIG=/etc/server-runner/scout', MIGRATION.read_text(encoding="utf-8"))

    def test_each_setting_comes_from_its_file_in_the_config_directory(self):
        from runner.scout import candidates

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "exclusions.txt").write_text("Example Staffing\n", encoding="utf-8")
            (root / "queries.txt").write_text("example recruiter query\n", encoding="utf-8")
            (root / "stack.txt").write_text("9 cobol\n", encoding="utf-8")
            (root / "notes.txt").write_text("Hi {name}, example note.\n", encoding="utf-8")
            clean = {name: value for name, value in os.environ.items() if name not in self.VARIABLES}
            with patch.dict(os.environ, clean, clear=True), patch.object(candidates, "CONFIG_DIR", root):
                self.assertEqual(candidates.excluded_companies(), ("example staffing",))
                self.assertEqual(candidates.search_queries("", 1), ["example recruiter query"])
                self.assertEqual(candidates.stack_terms(), {"cobol": 9})
                self.assertEqual(candidates.note_variants("ai"), ("Hi {name}, example note.",))
        for name in ("exclusions.txt", "queries.txt", "stack.txt", "notes.txt"):
            self.assertIn(name, MIGRATION.read_text(encoding="utf-8"))


class ReadmeInstallTest(unittest.TestCase):
    def test_the_installer_matches_the_migration_for_ownership_and_the_browser_script(self):
        installer = (ROOT / "deploy" / "install-revision.sh").read_text(encoding="utf-8")
        self.assertIn("APP_DIR=$PREFIX/opt/server-runner\n", installer)
        self.assertIn('NEW=$APP_DIR.new', installer)
        self.assertIn('chown -R root:root "$NEW"', installer)
        self.assertIn('chmod -R u=rwX,go=rX "$NEW"', installer)
        self.assertIn("BROWSER_SCRIPT=$PREFIX/opt/scout-browser/desktop-session.sh", installer)
        self.assertIn('install -m 0755 "$SOURCE/deploy/scout-browser/desktop-session.sh" "$BROWSER_SCRIPT"', installer)
        migration = MIGRATION.read_text(encoding="utf-8")
        self.assertIn('chown -R root:root "$APP_DIR.new"', migration)
        self.assertIn('chmod -R u=rwX,go=rX "$APP_DIR.new"', migration)


class UnitTest(unittest.TestCase):
    JOBS = {
        "server-runner-scout.service": "server_runner.py scout",
        "server-runner-invite.service": "server_runner.py scout",
        "server-runner-post.service": "server_runner.py post publish",
        "server-runner-metrics.service": "server_runner.py post metrics",
    }

    def test_every_job_runs_as_server_runner_from_the_new_checkout(self):
        for name, command in self.JOBS.items():
            with self.subTest(unit=name):
                values = unit_values(UNIT_DIR / name)
                self.assertEqual(values["User"], ["server-runner"])
                self.assertEqual(values["Group"], ["server-runner"])
                self.assertEqual(values["WorkingDirectory"], ["/opt/server-runner"])
                commands = values.get("ExecStart", []) + values.get("ExecStartPre", [])
                self.assertTrue(any(command in line for line in commands))
                for line in commands:
                    for script in re.findall(r"/opt/\S+\.py", line):
                        self.assertEqual(script, "/opt/server-runner/server_runner.py")

    def test_browser_jobs_keep_the_shared_lock(self):
        # Metrics lock in the unit; publishing and the invite run lock in code (runner/browser/lock.py),
        # around the browser part only.
        for line in unit_values(UNIT_DIR / "server-runner-metrics.service")["ExecStart"]:
            self.assertIn("/usr/bin/flock -w", line)
            self.assertIn(BROWSER_LOCK, line)
        post = (ROOT / "runner" / "poster" / "poster.py").read_text(encoding="utf-8")
        self.assertIn("with browser_lock(timeout=PUBLISH_LOCK_WAIT_SECONDS):\n        publish_in_browser(", post)
        self.assertNotIn("flock", unit_values(UNIT_DIR / "server-runner-post.service")["ExecStart"][0])
        from runner.browser.lock import BROWSER_LOCK as CODE_LOCK
        if sys.platform != "win32":
            self.assertEqual(str(CODE_LOCK), BROWSER_LOCK)
        self.assertIn("linkedin-browser.lock", str(CODE_LOCK))

    def test_scout_data_and_key_use_the_server_runner_paths(self):
        for name in ("server-runner-scout.service", "server-runner-invite.service"):
            text = (UNIT_DIR / name).read_text(encoding="utf-8")
            self.assertIn("--db /var/lib/server-runner/scout/scout.sqlite3", text)
            self.assertIn("--profile /var/lib/server-runner/scout/profile.local.md", text)
            self.assertNotIn("recruiter-scout", text)
        scout = unit_values(UNIT_DIR / "server-runner-scout.service")
        self.assertEqual(scout["LoadCredential"], [":".join(SHARED_KEY_CREDENTIAL)])

    def test_timers_keep_their_schedules(self):
        expected = {
            "server-runner-scout.timer": ("*-*-* 09:00:00 Europe/Bucharest", None),
            "server-runner-invite.timer": ("*-*-* 09:00:00 Europe/Bucharest", "10h"),
            "server-runner-post.timer": ("Mon,Tue,Thu *-*-* 12:00:00 Europe/Kyiv", None),
            "server-runner-metrics.timer": ("*-*-* 19:00:00 Europe/Kyiv", None),
        }
        for name, (calendar, delay) in expected.items():
            with self.subTest(timer=name):
                values = unit_values(UNIT_DIR / name)
                self.assertEqual(values["OnCalendar"], [calendar])
                self.assertEqual(values.get("RandomizedDelaySec", [None]), [delay])
                self.assertEqual(values["Persistent"], ["true"])
        self.assertEqual(sorted(path.name for path in UNIT_DIR.iterdir()),
                         sorted([*expected, *self.JOBS, "scout-browser.service", "scout-browser-login.service",
                                 "server-runner-engage.service", "server-runner-engage.timer",
                                 "server-runner-collect.service", "server-runner-collect.timer",
                                 "server-runner-apply-dou.service", "server-runner-apply-dou.timer",
                                 "server-runner-apply-companies.service", "server-runner-apply-companies.timer",
                                 "scout-view-proxy.service"]))


class MigrationScriptTest(unittest.TestCase):
    text = MIGRATION.read_text(encoding="utf-8")

    def position(self, fragment):
        index = self.text.find(fragment)
        self.assertGreaterEqual(index, 0, fragment)
        return index

    def test_old_timers_are_disabled_before_the_new_ones_are_enabled(self):
        stop = self.position('systemctl stop "${OLD_TIMERS[@]}"')
        backup = self.position('tar -czf "$BACKUP_DIR/server-runner-before.tgz"')
        disable = self.position('systemctl disable --now "${OLD_TIMERS[@]}"')
        install = self.position('install -m 0644 "$SOURCE"/deploy/systemd/')
        enable = self.position('systemctl enable --now "${NEW_TIMERS[@]}"')
        self.assertLess(stop, backup)
        self.assertLess(backup, disable)
        self.assertLess(disable, install)
        self.assertLess(install, enable)

    def test_it_refuses_to_run_next_to_a_running_job_or_over_existing_data(self):
        guard = self.position('if job_in_progress "$service"; then')
        self.assertLess(self.position('for service in "${ALL_SERVICES[@]}"; do'), guard)
        self.assertLess(guard, self.position("SWITCHING=1"))
        self.assertLess(guard, self.position("tar -czf"))
        self.assertIn("refusing to overwrite newer data", self.text)
        self.assertLess(self.position('same_key "$OLD_KEY" "$SHARED_KEY" || fail'), self.position("SWITCHING=1"))
        for service in ("recruiter-scout.service", "recruiter-scout-invite.service",
                        "server-runner-post.service", "server-runner-metrics.service"):
            self.assertIn(service, self.text[:guard])

    def test_the_browser_units_are_backed_up_and_lose_their_boot_start(self):
        backup = self.position('cp -a "$UNIT_DIR/$unit" "$BACKUP_DIR/units/"')
        self.assertIn("scout-browser.service scout-browser-login.service", self.text[backup - 400:backup])
        install = self.position('"$SOURCE"/deploy/systemd/*.service')
        disable = self.position("systemctl disable scout-browser.service")
        self.assertLess(backup, install)
        self.assertLess(install, disable)

    def test_the_boot_start_is_recorded_before_the_switch_begins(self):
        record = self.position("$(systemctl is-enabled scout-browser.service 2>/dev/null) == enabled")
        self.assertLess(record, self.position("SWITCHING=1"))
        self.assertLess(record, self.position("systemctl disable scout-browser.service"))

    def test_the_browser_user_can_read_the_new_code_before_timers_start(self):
        smoke = self.position('runuser -u scout-browser -- /usr/bin/python3 -B -c')
        self.assertIn("import runner.browser.tidy_tabs", self.text[smoke:smoke + 200])
        self.assertNotIn("demo.sqlite3", self.text)
        self.assertLess(self.position('deploy/scout-browser/desktop-session.sh" "$BROWSER_SCRIPT"'), smoke)
        self.assertLess(smoke, self.position('systemctl enable --now "${NEW_TIMERS[@]}"'))

    def test_the_browser_session_script_is_backed_up_and_replaced(self):
        self.assertLess(self.position('cp -a "$BROWSER_SCRIPT" "$BACKUP_DIR/desktop-session.sh"'),
                        self.position('deploy/scout-browser/desktop-session.sh" "$BROWSER_SCRIPT"'))

    def test_it_checks_exactly_one_active_timer_per_job(self):
        verify = self.text[self.position("Verifying exactly one active timer per job"):]
        for old, new in (("recruiter-scout.timer", "server-runner-scout.timer"),
                         ("recruiter-scout-invite.timer", "server-runner-invite.timer")):
            self.assertIn(f"{old} {new}", verify)
        self.assertIn('is-active --quiet "$old" && fail', verify)
        self.assertIn('is-active --quiet "$new" || fail', verify)

    def test_script_is_valid_bash(self):
        subprocess.run(["bash", "-n", str(MIGRATION)], check=True)


class MigrationFunctionsTest(unittest.TestCase):
    """Runs the script's own functions in bash with a fake systemctl."""

    def run_bash(self, body: str, state: str = "inactive") -> subprocess.CompletedProcess:
        script = MIGRATION.as_posix()
        program = (f'source "{script}"\n'
                   f'systemctl() {{ echo "{state}"; }}\n'
                   f'{body}\n')
        return subprocess.run(["bash", "-c", program], capture_output=True, text=True)

    def test_a_oneshot_job_in_any_running_state_counts_as_in_progress(self):
        for state in ("activating", "deactivating", "active", "reloading"):
            with self.subTest(state=state):
                self.assertEqual(self.run_bash("job_in_progress x.service", state).returncode, 0)
        for state in ("inactive", "failed"):
            with self.subTest(state=state):
                self.assertEqual(self.run_bash("job_in_progress x.service", state).returncode, 1)

    def test_failure_after_the_switch_prints_a_rollback_that_disables_new_timers_first(self):
        result = self.run_bash('STAMP=test; BACKUP_DIR=/root/backup; SWITCHING=1; fail "verify failed"')
        self.assertEqual(result.returncode, 1)
        hint = result.stderr
        self.assertIn("ERROR: verify failed", hint)
        disable_new = hint.index("systemctl disable --now server-runner-scout.timer server-runner-invite.timer")
        enable_old = hint.index("systemctl enable --now recruiter-scout.timer recruiter-scout-invite.timer")
        self.assertLess(disable_new, enable_old)
        self.assertIn("/opt/server-runner.old-test", hint)
        self.assertIn("/root/backup/desktop-session.sh", hint)
        self.assertIn("mv /var/lib/server-runner/scout /var/lib/server-runner/scout.rolled-back-test", hint)
        self.assertLess(hint.index("scout.rolled-back-test"), enable_old)

    def test_the_rollback_gives_back_a_boot_start_the_migration_removed(self):
        result = self.run_bash('STAMP=test; BACKUP_DIR=/root/backup; SWITCHING=1; BROWSER_WAS_ENABLED=1; '
                               'fail "verify failed"')
        self.assertEqual(result.returncode, 1)
        hint = result.stderr
        restore_units = hint.index("cp -a /root/backup/units/.")
        enable_browser = hint.index("systemctl enable --now scout-browser.service")
        enable_old = hint.index("systemctl enable --now recruiter-scout.timer")
        self.assertLess(restore_units, enable_browser)
        self.assertLess(enable_browser, enable_old)
        # A browser that had no boot start before the migration does not get one from the rollback.
        without = self.run_bash('STAMP=test; BACKUP_DIR=/root/backup; SWITCHING=1; fail "verify failed"')
        self.assertNotIn("scout-browser.service", without.stderr)

    def test_the_scout_key_must_equal_the_shared_key(self):
        with tempfile.TemporaryDirectory() as directory:
            old, shared, other = (Path(directory) / name for name in ("old", "shared", "other"))
            old.write_text("first value", encoding="utf-8")
            shared.write_text("first value", encoding="utf-8")
            other.write_text("second value", encoding="utf-8")
            check = lambda a, b: self.run_bash(f'same_key "{a.as_posix()}" "{b.as_posix()}"').returncode
            self.assertEqual(check(old, shared), 0)
            self.assertEqual(check(old, other), 1)
            self.assertEqual(check(old, Path(directory) / "missing"), 1)

    def test_failure_before_the_switch_prints_no_rollback(self):
        result = self.run_bash('fail "run as root"')
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: run as root", result.stderr)
        self.assertNotIn("To go back", result.stderr)

    def test_sourcing_the_script_does_not_start_the_migration(self):
        result = self.run_bash("echo sourced")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "sourced")


if __name__ == "__main__":
    unittest.main()
