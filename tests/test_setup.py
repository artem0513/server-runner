"""deploy/setup-new-server.sh with stubbed system commands in a scratch root; the desktop script's optional apps."""

import contextlib
import io
import os
import shutil
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "deploy" / "setup-new-server.sh"
DESKTOP = ROOT / "deploy" / "scout-browser" / "desktop-session.sh"
REVISION = "0123456789abcdef0123456789abcdef01234567"
KEY = "fixture-deepseek-key-0123456789"  # obviously fake; real keys never go into tests
UBUNTU = 'ID=ubuntu\nVERSION_ID="24.04"\n'


def tools_missing():
    if os.name == "nt":
        return "the setup script runs on the Linux host"
    missing = [tool for tool in ("bash", "flock", "sha256sum", "install") if shutil.which(tool) is None]
    return f"missing {', '.join(missing)}" if missing else ""


STUB = """#!/usr/bin/env bash
printf '%s\\n' "$(basename "$0") $*" >> "{log}"
"""

CURL = STUB + """
out="" header="" write=""
while (( $# )); do
  case $1 in
    -o) out=$2; shift 2 ;;
    -H) header=${{2#@}}; shift 2 ;;
    -w) write=$2; shift 2 ;;
    *) shift ;;
  esac
done
if [[ -n $header && -f $header ]]; then cat "$header" >> "{base}/headers.log"; fi
if [[ -n $out && $out != /dev/null ]]; then printf 'downloaded' > "$out"; fi
if [[ -n $write ]]; then printf '%s' "${{STUB_HTTP:-200}}"; fi
"""

SYSTEMCTL = STUB + """
case $1 in
  show) echo inactive ;;
  is-enabled) exit 1 ;;
esac
exit 0
"""


@unittest.skipIf(tools_missing(), tools_missing() or "")
class SetupScriptTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.prefix = self.base / "root"
        self.source = self.base / "server-runner"
        shutil.copytree(ROOT, self.source, ignore=shutil.ignore_patterns(".git", ".devframework", "__pycache__",
                                                                          "data", "outputs"))
        (self.source / "deploy/ARCHIVE_REVISION").write_text(REVISION + "\n", encoding="utf-8")
        self.log = self.base / "calls.log"
        self.bin = self.base / "bin"
        self.bin.mkdir()
        for name in ("apt-get", "useradd", "chown"):
            self.stub(name, STUB)
        # A fresh server has neither user; the host running the suite may have both.
        self.stub("id", STUB + "exit 1\n")
        self.stub("dpkg", STUB + 'echo "${{STUB_ARCH:-amd64}}"\n')
        self.stub("curl", CURL)
        self.stub("systemctl", SYSTEMCTL)
        self.os_release = self.base / "os-release"
        self.os_release.write_text(UBUNTU, encoding="utf-8")
        # Websockify already in place: the download is exercised in its own test.
        (self.prefix / "opt/scout-browser/vendor/websockify-0.13.0.dist-info").mkdir(parents=True)
        self.key_file = self.base / "key.txt"
        self.key_file.write_text(KEY + "\n", encoding="utf-8")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(body.format(log=self.log, base=self.base), encoding="utf-8")
        path.chmod(0o755)

    def setup(self, *args, **env):
        environment = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                       "SERVER_RUNNER_PREFIX": str(self.prefix), "SERVER_RUNNER_SYSTEMCTL": str(self.bin / "systemctl"),
                       "SERVER_RUNNER_SKIP_TESTS": "1", "SERVER_RUNNER_OS_RELEASE": str(self.os_release), **env}
        return subprocess.run(["bash", str(self.source / "deploy/setup-new-server.sh"), *args], env=environment,
                              capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)

    def calls(self):
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def stored_key(self):
        return self.prefix / "etc/server-runner/deepseek-api-key"

    def test_a_fresh_server_gets_key_packages_users_code_units_examples_and_a_running_browser(self):
        result = self.setup("--deepseek-key-file", str(self.key_file))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.stored_key().read_text(encoding="utf-8"), KEY + "\n")
        self.assertEqual(self.stored_key().stat().st_mode & 0o777, 0o600)
        calls = self.calls()
        self.assertTrue(any(call.startswith("apt-get install") and "xvfb" in call and "novnc" in call for call in calls))
        self.assertIn("useradd --system --user-group --home-dir /var/lib/server-runner --no-create-home "
                      "--shell /usr/sbin/nologin server-runner", calls)
        self.assertIn("chown root:root " + str(self.stored_key()), calls)
        self.assertEqual((self.prefix / "opt/server-runner/REVISION").read_text(encoding="utf-8").strip(), REVISION)
        self.assertTrue((self.prefix / "etc/systemd/system/server-runner-invite.timer").exists())
        self.assertTrue((self.prefix / "etc/systemd/system/scout-browser.service").exists())
        self.assertIn("systemctl start scout-browser-login.service", calls)
        self.assertIn("systemctl disable scout-browser.service", calls)
        self.assertFalse(any(call.startswith("systemctl enable") and ".timer" in call for call in calls))
        profile = self.prefix / "var/lib/server-runner/scout/profile.local.md"
        self.assertEqual(profile.read_bytes(), (ROOT / "profile.example.md").read_bytes())
        self.assertEqual(profile.stat().st_mode & 0o777, 0o600)
        self.assertTrue((self.prefix / "etc/server-runner/topics.txt").exists())
        self.assertEqual((self.prefix / "var/lib/server-runner/scout").stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.prefix / "var/lib/scout-browser").stat().st_mode & 0o777, 0o700)
        self.assertIn("ssh -L 6080:/run/scout-browser/view.sock", result.stdout)
        self.assertIn("systemctl enable --now server-runner-scout.timer", result.stdout)
        self.assertIn("DeepSeek accepted the key", result.stdout)

    def test_chrome_is_downloaded_and_installed_where_it_is_missing(self):
        result = self.setup("--deepseek-key-file", str(self.key_file),
                            SERVER_RUNNER_CHROME_COMMAND="no-such-chrome-binary")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        download = [call for call in calls if call.startswith("curl") and "google-chrome-stable_current_amd64.deb" in call]
        self.assertEqual(len(download), 1)
        self.assertTrue(any(call.startswith("apt-get install -y -q") and call.endswith("/chrome.deb") for call in calls))

    def test_the_pinned_websockify_wheel_is_downloaded_checked_and_importable(self):
        real_curl = shutil.which("curl")
        if real_curl is None or str(self.bin) in real_curl:
            self.skipTest("no real curl")
        # Only the websockify download goes to the network; the key check stays stubbed.
        self.stub("curl", STUB + f"""
for argument in "$@"; do
  if [[ $argument == https://files.pythonhosted.org/* ]]; then exec {real_curl} "$@"; fi
done
""" + CURL.split("\n", 2)[2])
        shutil.rmtree(self.prefix / "opt/scout-browser/vendor")
        result = self.setup("--deepseek-key-file", str(self.key_file))
        if "Could not resolve host" in result.stderr or "Failed to connect" in result.stderr:
            self.skipTest("no network on this host")
        self.assertEqual(result.returncode, 0, result.stderr)
        vendor = self.prefix / "opt/scout-browser/vendor"
        self.assertTrue((vendor / "websockify-0.13.0.dist-info").is_dir())
        probe = subprocess.run([sys.executable, "-c", "from websockify.websocketproxy import websockify_init"],
                               env={**os.environ, "PYTHONPATH": str(vendor)}, capture_output=True, text=True)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(vendor.stat().st_mode & 0o777, 0o755)
        before = len(self.calls())
        self.assertEqual(self.setup("--deepseek-key-file", str(self.key_file)).returncode, 0)
        self.assertFalse(any("pythonhosted" in call for call in self.calls()[before:]))

    def test_the_key_typed_at_the_hidden_prompt_is_stored_and_not_echoed(self):
        environment = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                       "SERVER_RUNNER_PREFIX": str(self.prefix), "SERVER_RUNNER_SYSTEMCTL": str(self.bin / "systemctl"),
                       "SERVER_RUNNER_SKIP_TESTS": "1", "SERVER_RUNNER_OS_RELEASE": str(self.os_release)}
        import pty  # POSIX only; this class is skipped elsewhere
        pid, terminal = pty.fork()
        if pid == 0:  # child: the script with the pty as its controlling terminal
            os.execve(shutil.which("bash"), ["bash", str(self.source / "deploy/setup-new-server.sh")], environment)
        output = b""
        typed = False
        while True:
            try:
                chunk = os.read(terminal, 4096)
            except OSError:
                break
            if not chunk:
                break
            output += chunk
            if not typed and b"DeepSeek API key" in output:
                os.write(terminal, KEY.encode() + b"\n")
                typed = True
        _, status = os.waitpid(pid, 0)
        text = output.decode(errors="replace")
        self.assertTrue(typed, text[-2000:])
        self.assertEqual(os.waitstatus_to_exitcode(status), 0, text[-2000:])
        self.assertNotIn(KEY, text)
        self.assertEqual(self.stored_key().read_text(encoding="utf-8"), KEY + "\n")

    def test_the_printed_dry_run_command_is_accepted_by_the_cli(self):
        result = self.setup("--deepseek-key-file", str(self.key_file))
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.split("runuser -u server-runner -- python3 -B /opt/server-runner/server_runner.py ", 1)[1]
        command = " ".join(lines.split("\n\n", 1)[0].replace("\\\n", " ").split())
        argv = command.split()
        self.assertIn("--dry-run", argv)
        sys.path.insert(0, str(ROOT))
        import server_runner
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "profile.md"
            profile.write_text("brief", encoding="utf-8")
            argv = [str(profile) if item.endswith("profile.local.md") else
                    str(Path(directory) / "scout.sqlite3") if item.endswith("scout.sqlite3") else item for item in argv]
            from unittest.mock import patch
            with patch("runner.scout.cli.run_invites", return_value={"status": "ok", "sent": 0}) as run_call, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(server_runner.main(argv), 0)
        self.assertTrue(run_call.call_args.kwargs["dry_run"])
        self.assertFalse(run_call.call_args.kwargs["pause"])

    def test_the_key_never_appears_on_a_command_line_or_in_the_output(self):
        result = self.setup("--deepseek-key-file", str(self.key_file))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(KEY in call for call in self.calls()))
        self.assertNotIn(KEY, result.stdout + result.stderr)
        self.assertEqual((self.base / "headers.log").read_text(encoding="utf-8"), f"Authorization: Bearer {KEY}\n")

    def test_a_rejected_key_stops_before_anything_is_stored_or_installed_beyond_packages(self):
        result = self.setup("--deepseek-key-file", str(self.key_file), STUB_HTTP="401")
        self.assertEqual(result.returncode, 1)
        self.assertIn("DeepSeek rejected the key", result.stderr)
        self.assertFalse(self.stored_key().exists())
        self.assertFalse((self.prefix / "opt/server-runner").exists())

    def test_an_unreachable_check_can_be_skipped(self):
        result = self.setup("--deepseek-key-file", str(self.key_file), STUB_HTTP="000")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--skip-key-check", result.stderr)
        result = self.setup("--deepseek-key-file", str(self.key_file), "--skip-key-check", STUB_HTTP="000")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.stored_key().exists())

    def test_empty_keys_and_keys_with_spaces_are_refused(self):
        for text in ("\n", "two words\n"):
            with self.subTest(text=text):
                self.key_file.write_text(text, encoding="utf-8")
                result = self.setup("--deepseek-key-file", str(self.key_file))
                self.assertEqual(result.returncode, 1)
                self.assertFalse(self.stored_key().exists())
                self.assertEqual(self.calls(), [line for line in self.calls() if not line.startswith("apt-get")])

    def test_a_second_run_keeps_key_and_edited_config_and_updates_the_code(self):
        self.assertEqual(self.setup("--deepseek-key-file", str(self.key_file)).returncode, 0)
        profile = self.prefix / "var/lib/server-runner/scout/profile.local.md"
        profile.write_text("my own profile\n", encoding="utf-8")
        (self.prefix / "var/lib/server-runner/scout/invites.sqlite3").write_bytes(b"data")
        other = self.base / "other-key.txt"
        other.write_text("sk-other\n", encoding="utf-8")
        result = self.setup("--deepseek-key-file", str(other))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Keeping the DeepSeek key", result.stdout)
        self.assertEqual(self.stored_key().read_text(encoding="utf-8"), KEY + "\n")
        self.assertEqual(profile.read_text(encoding="utf-8"), "my own profile\n")
        self.assertEqual((self.prefix / "var/lib/server-runner/scout/invites.sqlite3").read_bytes(), b"data")
        self.assertTrue((self.prefix / "opt/server-runner.prev").is_dir())
        result = self.setup("--deepseek-key-file", str(other), "--replace-key")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.stored_key().read_text(encoding="utf-8"), "sk-other\n")

    def test_other_systems_and_archives_without_a_revision_are_refused(self):
        self.os_release.write_text('ID=debian\nVERSION_ID="12"\n', encoding="utf-8")
        result = self.setup("--deepseek-key-file", str(self.key_file))
        self.assertIn("Ubuntu 24.04 only", result.stderr)
        self.os_release.write_text(UBUNTU, encoding="utf-8")
        result = self.setup("--deepseek-key-file", str(self.key_file), STUB_ARCH="arm64")
        self.assertIn("amd64", result.stderr)
        (self.source / "deploy/ARCHIVE_REVISION").write_text("$Format:%H$\n", encoding="utf-8")
        result = self.setup("--deepseek-key-file", str(self.key_file))
        self.assertEqual(result.returncode, 1)
        self.assertIn("git archive", result.stderr)
        self.assertEqual(self.calls(), [line for line in self.calls() if line.startswith("dpkg")])

    def test_a_checkout_is_installed_under_its_head_only_when_the_tree_is_clean(self):
        if shutil.which("git") is None:
            self.skipTest("no git")
        (self.source / "deploy/ARCHIVE_REVISION").write_text("$Format:%H$\n", encoding="utf-8")
        git = ["git", "-C", str(self.source), "-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "fixture"]):
            subprocess.run(git + args, check=True, capture_output=True)
        head = subprocess.run(git + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        readme = self.source / "README.md"
        readme.write_text(readme.read_text(encoding="utf-8") + "local edit\n", encoding="utf-8")
        result = self.setup("--deepseek-key-file", str(self.key_file))
        self.assertEqual(result.returncode, 1)
        self.assertIn("uncommitted changes", result.stderr)
        self.assertFalse((self.prefix / "opt/server-runner").exists())
        self.assertFalse(any(call.startswith("apt-get") for call in self.calls()))
        subprocess.run(git + ["checkout", "-q", "--", "README.md"], check=True, capture_output=True)
        result = self.setup("--deepseek-key-file", str(self.key_file))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.prefix / "opt/server-runner/REVISION").read_text(encoding="utf-8").strip(), head)

    def test_without_a_terminal_the_key_prompt_asks_for_a_key_file(self):
        result = subprocess.run(["setsid", "bash", str(self.source / "deploy/setup-new-server.sh")],
                                env={**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                                     "SERVER_RUNNER_PREFIX": str(self.prefix), "SERVER_RUNNER_SKIP_TESTS": "1",
                                     "SERVER_RUNNER_SYSTEMCTL": str(self.bin / "systemctl"),
                                     "SERVER_RUNNER_OS_RELEASE": str(self.os_release)},
                                capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 1)
        self.assertIn("pass --deepseek-key-file PATH", result.stderr)
        self.assertFalse(any(call.startswith("apt-get") for call in self.calls()))

    def test_a_websockify_download_that_does_not_match_its_checksum_is_refused(self):
        shutil.rmtree(self.prefix / "opt/scout-browser/vendor")
        result = self.setup("--deepseek-key-file", str(self.key_file))
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not match its checksum", result.stderr)
        self.assertFalse((self.prefix / "opt/scout-browser/vendor").exists())
        self.assertFalse(self.stored_key().exists())


class ArchiveRevisionTest(unittest.TestCase):
    def test_git_archive_substitutes_the_commit_into_the_revision_file(self):
        self.assertIn("deploy/ARCHIVE_REVISION export-subst", (ROOT / ".gitattributes").read_text(encoding="utf-8"))
        stamped = (ROOT / "deploy/ARCHIVE_REVISION").read_text(encoding="utf-8").strip()
        if shutil.which("git") is None or not (ROOT / ".git").exists():
            # Running from an archive (as on the host): the placeholder must already be the commit hash.
            self.assertRegex(stamped, r"^[0-9a-f]{40}$")
            return
        self.assertEqual(stamped, "$Format:%H$")
        archived = subprocess.run(["git", "archive", "HEAD", "deploy/ARCHIVE_REVISION"], cwd=ROOT,
                                  capture_output=True, check=True).stdout
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                              check=True).stdout.strip()
        self.assertIn(head.encode(), archived)


@unittest.skipIf(os.name == "nt" or shutil.which("bash") is None, "needs bash")
class DesktopAppsTest(unittest.TestCase):
    """Only the optional-app block, run in isolation: a missing app must not join the waited pids."""

    def block(self):
        text = DESKTOP.read_text(encoding="utf-8")
        start = text.index("# Optional desktop apps")
        return text[start:text.index("\nwait -n", start)]

    def run_block(self, with_app):
        with tempfile.TemporaryDirectory() as directory:
            bin_dir = Path(directory) / "bin"
            bin_dir.mkdir()
            (Path(directory) / "logs").mkdir()
            if with_app:
                (bin_dir / "chatgpt").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (bin_dir / "chatgpt").chmod(0o755)
            script = "pids=()\n" + self.block() + '\necho "count=${#pids[@]}"\nwait\n'
            # PATH holds only the stub directory: a real chatgpt on the host must not count.
            result = subprocess.run([shutil.which("bash"), "-c", script], capture_output=True, text=True, timeout=30,
                                    env={"PATH": str(bin_dir), "HOME": directory})
        return result.stdout.strip()

    def test_a_missing_app_is_skipped_and_an_installed_one_is_started(self):
        self.assertEqual(self.run_block(with_app=False), "count=0")
        self.assertEqual(self.run_block(with_app=True), "count=1")

    def test_the_desktop_no_longer_starts_chatgpt_unconditionally(self):
        self.assertNotIn("\nchatgpt --disable-gpu", DESKTOP.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
