import contextlib
import importlib
import io
import re
import shutil
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server_runner  # noqa: E402

UNIT_DIR = ROOT / "deploy" / "systemd"
MIGRATION = ROOT / "deploy" / "migrate-from-recruiter-scout.sh"
BROWSER_LOCK = "/run/lock/linkedin-browser.lock"
OLD_NAMES = re.compile(r"RECRUITER_SCOUT|/etc/recruiter-scout")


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
        for name in ("server-runner-invite.service", "server-runner-post.service", "server-runner-metrics.service"):
            with self.subTest(unit=name):
                for line in unit_values(UNIT_DIR / name)["ExecStart"]:
                    self.assertIn(f"/usr/bin/flock -w", line)
                    self.assertIn(BROWSER_LOCK, line)

    def test_scout_data_and_key_use_the_server_runner_paths(self):
        for name in ("server-runner-scout.service", "server-runner-invite.service"):
            text = (UNIT_DIR / name).read_text(encoding="utf-8")
            self.assertIn("--db /var/lib/server-runner/scout/scout.sqlite3", text)
            self.assertIn("--profile /var/lib/server-runner/scout/profile.local.md", text)
            self.assertNotIn("recruiter-scout", text)
        scout = unit_values(UNIT_DIR / "server-runner-scout.service")
        self.assertEqual(scout["LoadCredential"], ["deepseek-api-key:/etc/server-runner/deepseek-api-key"])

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
                         sorted([*expected, *self.JOBS]))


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

    def test_it_refuses_to_run_next_to_an_active_job_or_over_existing_data(self):
        self.assertIn('systemctl is-active --quiet "$service"', self.text)
        self.assertIn("refusing to overwrite newer data", self.text)
        self.assertLess(self.position("is-active --quiet \"$service\""), self.position("tar -czf"))

    def test_it_checks_exactly_one_active_timer_per_job(self):
        verify = self.text[self.position("Verifying exactly one active timer per job"):]
        for old, new in (("recruiter-scout.timer", "server-runner-scout.timer"),
                         ("recruiter-scout-invite.timer", "server-runner-invite.timer")):
            self.assertIn(f"{old} {new}", verify)
        self.assertIn('is-active --quiet "$old" && fail', verify)
        self.assertIn('is-active --quiet "$new" || fail', verify)

    @unittest.skipUnless(shutil.which("bash"), "bash is not installed")
    def test_script_is_valid_bash(self):
        subprocess.run(["bash", "-n", str(MIGRATION)], check=True)


if __name__ == "__main__":
    unittest.main()
