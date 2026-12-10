"""tools/deploy.py and deploy/install-revision.sh: what is installed, when it is refused, how it rolls back."""

import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "install-revision.sh"
REVISION = "0123456789abcdef0123456789abcdef01234567"


def load_deploy_tool():
    spec = importlib.util.spec_from_file_location("deploy_tool", ROOT / "tools" / "deploy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Completed:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class DeployToolTest(unittest.TestCase):
    def setUp(self):
        self.tool = load_deploy_tool()
        self.calls = []
        self.dirty = b""
        self.published = 0
        self.remote = Completed(0, b"VERIFY PASS\n")

    def fake_run(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if command[0] == "git":
            action = command[1]
            if action == "status":
                return Completed(stdout=self.dirty)
            if action == "rev-parse":
                return Completed(stdout=REVISION.encode() + b"\n")
            if action == "merge-base":
                return Completed(returncode=self.published)
            if action == "archive":
                return Completed(stdout=b"TAR")
            return Completed()
        return self.remote

    def deploy(self, *extra):
        with patch.object(self.tool.subprocess, "run", side_effect=self.fake_run), \
                patch.object(self.tool.sys, "stdout") as out:
            code = self.tool.main(["root@host.invalid", "--key", "key", *extra])
        printed = "".join(call.args[0] for call in out.write.call_args_list)
        return code, printed

    def ssh_call(self):
        return next(((command, kwargs) for command, kwargs in self.calls if command[0] == "ssh"), None)

    def test_a_dirty_tree_is_refused_before_anything_is_sent(self):
        self.dirty = b" M runner/scout/cli.py\n"
        code, printed = self.deploy()
        self.assertEqual(code, 1)
        self.assertIn("dirty", printed)
        self.assertIsNone(self.ssh_call())

    def test_a_head_that_is_not_on_origin_main_is_refused(self):
        self.published = 1
        code, printed = self.deploy()
        self.assertEqual(code, 1)
        self.assertIn("not on origin/main", printed)
        self.assertIsNone(self.ssh_call())

    def test_allow_unpushed_skips_the_published_check(self):
        self.published = 1
        code, _ = self.deploy("--allow-unpushed")
        self.assertEqual(code, 0)
        self.assertFalse(any(command[1] == "merge-base" for command, _ in self.calls if command[0] == "git"))

    def test_the_archive_goes_to_the_installer_of_the_same_revision(self):
        code, printed = self.deploy()
        command, kwargs = self.ssh_call()
        self.assertEqual(code, 0)
        self.assertEqual(kwargs["input"], b"TAR")
        self.assertEqual(command[:4], ["ssh", "-i", "key", "-o"])
        self.assertIn("IdentitiesOnly=yes", command)
        self.assertTrue(command[-1].endswith(f'install-revision.sh" "$d" {REVISION} install'))
        self.assertIn("trap 'rm -rf \"$d\"' EXIT", command[-1])
        self.assertIn(f"RESULT PASS: {REVISION[:12]} deployed", printed)

    def test_check_mode_and_a_failing_host_are_reported(self):
        self.remote = Completed(4, b"", b"DEPLOY REFUSED: running now\n")
        code, printed = self.deploy("--check")
        self.assertEqual(code, 4)
        self.assertTrue(self.ssh_call()[0][-1].endswith(" check"))
        self.assertIn("DEPLOY REFUSED", printed)
        self.assertIn("RESULT FAIL", printed)


def shell_tools_missing():
    if os.name == "nt":
        return "the installer runs on the Linux host"
    missing = [tool for tool in ("bash", "flock", "sha256sum", "install") if shutil.which(tool) is None]
    return f"missing {', '.join(missing)}" if missing else ""


@unittest.skipIf(shell_tools_missing(), shell_tools_missing() or "")
class InstallRevisionTest(unittest.TestCase):
    """The installer in a scratch root with a scripted systemctl."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.prefix = self.base / "root"
        self.source = self.base / "source"
        self.source.mkdir()
        for item in ("server_runner.py", "runner", "README.md", "profile.example.md", "deploy"):
            target = self.source / item
            if (ROOT / item).is_dir():
                shutil.copytree(ROOT / item, target, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(ROOT / item, target)
        (self.prefix / "opt/scout-browser").mkdir(parents=True)
        (self.prefix / "opt/scout-browser/desktop-session.sh").write_text("old desktop\n", encoding="utf-8")
        self.data = self.prefix / "var/lib/server-runner/scout/invites.sqlite3"
        self.data.parent.mkdir(parents=True)
        self.data.write_bytes(b"data that must stay")
        self.config = self.prefix / "etc/server-runner/topics.txt"
        self.config.parent.mkdir(parents=True)
        self.config.write_text("config that must stay\n", encoding="utf-8")
        self.log = self.base / "systemctl.log"
        self.states = self.base / "states"
        self.states.mkdir()
        self.enabled = {"server-runner-scout.timer", "server-runner-invite.timer"}
        self.fail_reload = False
        self.systemctl = self.base / "systemctl"
        self.systemctl.write_text(textwrap.dedent(f"""\
            #!/usr/bin/env bash
            echo "$*" >> {self.log}
            case $1 in
              show) unit=${{@: -1}}; cat "{self.states}/$unit" 2>/dev/null || echo inactive ;;
              is-enabled) if [[ -e "{self.states}/enabled-${{@: -1}}" ]]; then
                            [[ $2 == --quiet ]] || echo enabled
                          else
                            # Like real systemd for a unit without [Install]: "static", exit 0.
                            [[ $2 == --quiet ]] || echo static
                            [[ ${{@: -1}} == scout-browser.service ]]
                          fi ;;
              daemon-reload) [[ ! -e "{self.states}/fail-reload" ]] ;;
              *) exit 0 ;;
            esac
            """), encoding="utf-8")
        self.systemctl.chmod(0o755)

    def install(self, mode="install", skip_tests=True):
        for name in self.enabled:
            (self.states / f"enabled-{name}").touch()
        if self.fail_reload:
            (self.states / "fail-reload").touch()
        environment = {**os.environ, "SERVER_RUNNER_PREFIX": str(self.prefix),
                       "SERVER_RUNNER_SYSTEMCTL": str(self.systemctl), "SERVER_RUNNER_PYTHON": sys.executable}
        if skip_tests:
            environment["SERVER_RUNNER_SKIP_TESTS"] = "1"
        return subprocess.run(["bash", str(SCRIPT), str(self.source), REVISION, mode], env=environment,
                              capture_output=True, text=True, timeout=300)

    def systemctl_calls(self):
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def app(self):
        return self.prefix / "opt/server-runner"

    def previous_install(self):
        app = self.app()
        (app / "runner").mkdir(parents=True)
        (app / "server_runner.py").write_text("old code\n", encoding="utf-8")
        units = self.prefix / "etc/systemd/system"
        units.mkdir(parents=True)
        (units / "server-runner-invite.service").write_text("old unit\n", encoding="utf-8")

    def assert_data_untouched(self):
        self.assertEqual(self.data.read_bytes(), b"data that must stay")
        self.assertEqual(self.config.read_text(encoding="utf-8"), "config that must stay\n")

    def test_a_fresh_install_copies_code_units_and_desktop_script_and_verifies_them(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("VERIFY PASS", result.stdout)
        self.assertIn("desktop-session.sh matches", result.stdout)
        app = self.app()
        self.assertEqual((app / "REVISION").read_text(encoding="utf-8").strip(), REVISION)
        self.assertEqual((app / "server_runner.py").read_bytes(), (ROOT / "server_runner.py").read_bytes())
        self.assertFalse((app / "deploy").exists())
        self.assertFalse((app / "tests").exists())
        for unit in (ROOT / "deploy/systemd").iterdir():
            installed = self.prefix / "etc/systemd/system" / unit.name
            self.assertEqual(hashlib.sha256(installed.read_bytes()).digest(), hashlib.sha256(unit.read_bytes()).digest())
        self.assertEqual((self.prefix / "opt/scout-browser/desktop-session.sh").read_bytes(),
                         (ROOT / "deploy/scout-browser/desktop-session.sh").read_bytes())
        calls = self.systemctl_calls()
        self.assertIn("daemon-reload", calls)
        self.assertIn("restart server-runner-scout.timer", calls)
        self.assertIn("restart server-runner-invite.timer", calls)
        self.assertNotIn("restart server-runner-post.timer", calls)
        self.assertIn("server-runner-post.timer is not enabled", result.stdout)
        self.assert_data_untouched()

    def test_the_previous_copy_is_kept_beside_the_new_one(self):
        self.previous_install()
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.app().parent / "server-runner.prev/server_runner.py").read_text(encoding="utf-8"),
                         "old code\n")
        self.assert_data_untouched()

    def test_a_running_job_refuses_the_deploy_and_changes_nothing(self):
        self.previous_install()
        (self.states / "server-runner-invite.service").write_text("active\n", encoding="utf-8")
        result = self.install()
        self.assertEqual(result.returncode, 4)
        self.assertIn("server-runner-invite(active)", result.stderr)
        self.assertEqual((self.app() / "server_runner.py").read_text(encoding="utf-8"), "old code\n")
        self.assertFalse((self.app().parent / "server-runner.new").exists())
        self.assertNotIn("daemon-reload", self.systemctl_calls())

    def test_a_running_application_refuses_the_deploy(self):
        # A oneshot job reports "activating" for as long as it runs.
        self.previous_install()
        (self.states / "server-runner-apply-dou.service").write_text("activating\n", encoding="utf-8")
        result = self.install()
        self.assertEqual(result.returncode, 4)
        self.assertIn("server-runner-apply-dou(activating)", result.stderr)
        self.assertEqual((self.app() / "server_runner.py").read_text(encoding="utf-8"), "old code\n")

    def test_a_held_browser_lock_refuses_the_deploy(self):
        self.previous_install()
        lock = self.prefix / "run/lock/linkedin-browser.lock"
        lock.parent.mkdir(parents=True)
        lock.touch()
        holder = subprocess.Popen(["flock", str(lock), "sleep", "30"])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        for _ in range(50):
            if subprocess.run(["flock", "-n", str(lock), "true"]).returncode != 0:
                break
            subprocess.run(["sleep", "0.1"])
        result = self.install()
        self.assertEqual(result.returncode, 4)
        self.assertIn("is held by a job", result.stderr)
        self.assertEqual((self.app() / "server_runner.py").read_text(encoding="utf-8"), "old code\n")

    def test_check_mode_reports_and_changes_nothing(self):
        self.previous_install()
        result = self.install(mode="check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CHECK PASS", result.stdout)
        self.assertIn("unit would change: server-runner-invite.service", result.stdout)
        self.assertEqual((self.app() / "server_runner.py").read_text(encoding="utf-8"), "old code\n")
        self.assertEqual((self.prefix / "etc/systemd/system/server-runner-invite.service").read_text(encoding="utf-8"),
                         "old unit\n")
        self.assertEqual(self.systemctl_calls(), [line for line in self.systemctl_calls() if line.startswith("show")])

    def test_a_failure_after_the_swap_restores_the_previous_code_and_units(self):
        self.previous_install()
        self.fail_reload = True
        # An older install started the browser at boot; the rollback must give that back.
        self.enabled.add("scout-browser.service")
        result = self.install()
        calls = self.systemctl_calls()
        self.assertIn("disable scout-browser.service", calls)
        self.assertGreater(calls.index("enable scout-browser.service"), calls.index("disable scout-browser.service"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rolling back", result.stdout)
        self.assertEqual((self.app() / "server_runner.py").read_text(encoding="utf-8"), "old code\n")
        units = self.prefix / "etc/systemd/system"
        self.assertEqual((units / "server-runner-invite.service").read_text(encoding="utf-8"), "old unit\n")
        self.assertFalse((units / "server-runner-scout.service").exists())
        self.assertEqual((self.prefix / "opt/scout-browser/desktop-session.sh").read_text(encoding="utf-8"),
                         "old desktop\n")
        self.assertFalse((self.app().parent / "server-runner.new").exists())

    def test_a_browser_without_a_boot_start_is_left_alone(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.systemctl_calls()
        self.assertIn("is-enabled scout-browser.service", calls)
        self.assertNotIn("disable scout-browser.service", calls)

    def test_a_failed_move_of_the_installed_copy_leaves_it_in_place(self):
        self.previous_install()
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        real_mv = shutil.which("mv")
        app = self.app()
        (bin_dir / "mv").write_text(textwrap.dedent(f"""\
            #!/usr/bin/env bash
            if [[ $1 == "{app}" && $2 == "{app}.prev" ]]; then echo "mv: refused by the test" >&2; exit 1; fi
            exec {real_mv} "$@"
            """), encoding="utf-8")
        (bin_dir / "mv").chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
            result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((app / "server_runner.py").read_text(encoding="utf-8"), "old code\n")
        self.assertFalse((app.parent / "server-runner.new").exists())
        self.assertNotIn("daemon-reload", self.systemctl_calls())

    def test_a_desktop_script_that_lands_wrong_fails_the_verification_and_rolls_back(self):
        self.previous_install()
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        real_install = shutil.which("install")
        target = self.prefix / "opt/scout-browser/desktop-session.sh"
        (bin_dir / "install").write_text(textwrap.dedent(f"""\
            #!/usr/bin/env bash
            {real_install} "$@" || exit
            if [[ ${{@: -1}} == "{target}" ]]; then echo corrupted >> "{target}"; fi
            """), encoding="utf-8")
        (bin_dir / "install").chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
            result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("desktop-session.sh differs", result.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "old desktop\n")
        self.assertEqual((self.app() / "server_runner.py").read_text(encoding="utf-8"), "old code\n")

    def test_a_failing_suite_installs_nothing(self):
        self.previous_install()
        tests = self.source / "tests"
        tests.mkdir()
        (tests / "test_broken.py").write_text(
            "import unittest\nclass Broken(unittest.TestCase):\n    def test_broken(self):\n        self.fail('x')\n",
            encoding="utf-8")
        result = self.install(skip_tests=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("test suite failed", result.stderr)
        self.assertEqual((self.app() / "server_runner.py").read_text(encoding="utf-8"), "old code\n")

    def test_a_short_or_malformed_revision_is_refused(self):
        result = subprocess.run(["bash", str(SCRIPT), str(self.source), "abc123"], capture_output=True, text=True,
                                env={**os.environ, "SERVER_RUNNER_PREFIX": str(self.prefix)})
        self.assertEqual(result.returncode, 1)
        self.assertIn("full commit hash", result.stderr)


class HostRunnerTest(unittest.TestCase):
    """tools/run_tests_on_host.py forwards the unittest arguments it is given to the host."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("host_runner", ROOT / "tools" / "run_tests_on_host.py")
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        self.calls = []
        self.dirty = b""

    def fake_run(self, command, **kwargs):
        self.calls.append(command)
        if command[0] == "git":
            if command[1] == "status":
                return Completed(stdout=self.dirty)
            if command[1] == "rev-parse":
                return Completed(stdout=b"abc1234\n")
            return Completed(stdout=b"TAR")
        return Completed(0, b"", b"Ran 1 test\n\nOK\n")

    def remote(self, *argv):
        with patch.object(self.tool.subprocess, "run", side_effect=self.fake_run), \
                patch.object(self.tool.sys, "stdout"):
            code = self.tool.main(list(argv))
        ssh = [command for command in self.calls if command[0] == "ssh"]
        return code, (ssh[0] if ssh else None)

    def test_the_positional_form_runs_the_whole_verbose_suite(self):
        code, ssh = self.remote("root@host.invalid", "--key", "key")
        self.assertEqual(code, 0)
        self.assertEqual(ssh[-2], "root@host.invalid")
        self.assertTrue(ssh[-1].endswith("python3 -B -m unittest discover -s tests -v"))

    def test_the_option_form_forwards_the_unittest_arguments(self):
        code, ssh = self.remote("--host=root@host.invalid", "--key=key", "discover", "-s", "tests", "-p", "test_deploy*.py")
        self.assertEqual(code, 0)
        self.assertEqual(ssh[-2], "root@host.invalid")
        self.assertTrue(ssh[-1].endswith("python3 -B -m unittest discover -s tests -p 'test_deploy*.py'"))

    def test_with_host_given_a_first_positional_word_is_a_unittest_argument(self):
        code, ssh = self.remote("--host=root@host.invalid", "--key=key", "test_deploy", "-v")
        self.assertEqual(code, 0)
        self.assertTrue(ssh[-1].endswith("python3 -B -m unittest test_deploy -v"))

    def test_a_dirty_tree_or_a_missing_host_is_refused(self):
        self.dirty = b" M x\n"
        code, ssh = self.remote("root@host.invalid", "--key", "key")
        self.assertEqual((code, ssh), (1, None))
        with patch.object(self.tool.sys, "stderr"), self.assertRaises(SystemExit):
            self.tool.main(["--key", "key"])


class DeployDocsTest(unittest.TestCase):
    def test_the_readme_installs_through_the_tool_not_by_hand(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("tools/deploy.py", text)
        self.assertNotIn("cp -a server_runner.py runner README.md profile.example.md /opt/server-runner/", text)

    def test_the_busy_check_covers_every_job_unit(self):
        text = SCRIPT.read_text(encoding="utf-8")
        listed = text[text.index("\nJOBS=(") + len("\nJOBS=("):text.index(")", text.index("\nJOBS=("))].split()
        units = sorted(path.stem for path in (ROOT / "deploy" / "systemd").glob("server-runner-*.service"))
        self.assertEqual(sorted(listed), units)


def real_systemd_missing():
    if os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() != 0:
        return "needs root on Linux"
    if shutil.which("systemctl") is None or not Path("/run/systemd/system").is_dir():
        return "needs a running systemd"
    return ""


@unittest.skipIf(real_systemd_missing(), real_systemd_missing() or "")
class RealSystemdBootStartTest(unittest.TestCase):
    """What the installers rely on: an old boot link is still seen and removed after the unit loses [Install]."""

    NAME = "server-runner-test-boot-probe.service"

    def setUp(self):
        self.unit = Path("/etc/systemd/system") / self.NAME
        self.link = Path("/etc/systemd/system/multi-user.target.wants") / self.NAME
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.link.unlink(missing_ok=True)
        self.unit.unlink(missing_ok=True)
        subprocess.run(["systemctl", "daemon-reload"], check=False)

    def systemctl(self, *args):
        return subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=60)

    def test_is_enabled_sees_and_disable_removes_a_boot_link_of_a_unit_without_install(self):
        self.unit.write_text("[Unit]\nDescription=probe\n[Service]\nType=oneshot\nExecStart=/bin/true\n"
                             "[Install]\nWantedBy=multi-user.target\n", encoding="utf-8")
        self.systemctl("daemon-reload")
        self.assertEqual(self.systemctl("enable", self.NAME).returncode, 0)
        self.assertTrue(self.link.is_symlink())
        # The new file, as deploy/systemd/scout-browser.service: no [Install], stopped when unneeded.
        self.unit.write_text("[Unit]\nDescription=probe\nStopWhenUnneeded=yes\n[Service]\nType=oneshot\n"
                             "ExecStart=/bin/true\n", encoding="utf-8")
        self.systemctl("daemon-reload")
        self.assertEqual(self.systemctl("is-enabled", self.NAME).stdout.strip(), "enabled")
        self.assertEqual(self.systemctl("disable", self.NAME).returncode, 0)
        self.assertFalse(self.link.exists() or self.link.is_symlink())
        # Without the link the unit is "static", and is-enabled still exits 0: only the word tells.
        self.assertEqual(self.systemctl("is-enabled", self.NAME).stdout.strip(), "static")
        self.assertEqual(self.systemctl("is-enabled", "--quiet", self.NAME).returncode, 0)


if __name__ == "__main__":
    unittest.main()
