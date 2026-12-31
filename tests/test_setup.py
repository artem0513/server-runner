"""deploy/setup-new-server.sh with stubbed system commands in a scratch root; the desktop script's optional apps."""

import contextlib
import io
import os
import shutil
import sys
import subprocess
import tempfile
import time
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


# The job-search questions in the order the script asks them, with what the tests type.
JOB_SEARCH_REPLIES = [
    (b"Where do you live?", "  Lisbon, Portugal  "),
    (b"right to work", "Portugal"),
    (b"Work formats", ""),
    (b"Where to apply", "any EU country, remote worldwide"),
    (b"never fit", "US-only roles"),
    (b"Levels that fit", "Middle, Senior"),
    (b"Priority", "remote worldwide;  remote in the EU ; ;office in Portugal"),
    (b"DOU searches", "Python, C#, https://jobs.dou.ua/vacancies/?category=Python"),
    (b"straight to companies", "eu, ua"),
    (b"main words of your stack", "Python, Django"),
    (b"Other words of your stack", "AWS"),
    (b"job titles that never fit", "junior, QA"),
    (b"How many companies", "3"),
    (b"recruiters go first", "Portugal, Portugal abroad"),
    (b"Languages besides English", "Portugal pt"),
]
EXPECTED_COMPANIES = ["regions: eu, ua", "main: Python, Django", "stack: AWS", "skip: junior, QA", "daily limit: 3"]
EXPECTED_RECRUITERS = ["priority: Portugal, Portugal abroad", "notes: Portugal pt"]
EXPECTED_ANSWERS = """# Answers for application forms (the model uses only these facts plus the CV)

## Work authorization
- Lives in Lisbon, Portugal.
- Has the right to work in: Portugal. Never claim a right to work anywhere else.

## Locations and formats
- Work formats that fit: remote, hybrid and office.
- Apply to roles in or open to: any EU country, remote worldwide. Apply also when such a role asks to live or work there.
- Not a fit: US-only roles.
- These answers override the location and format lines of the profile, which are for the recruiter search.

## Level
- Levels that fit: Middle, Senior. Other levels do not.

## Priority (most wanted first)
1. remote worldwide
2. remote in the EU
3. office in Portugal
"""


def run_in_terminal(argv, environment, replies, timeout=120):
    """Runs argv with a pseudo-terminal as its controlling terminal and types each reply once its prompt
    shows up, in order. Returns (exit code, everything the terminal showed)."""
    import pty  # POSIX only; the tests using it are skipped elsewhere
    import select
    pid, terminal = pty.fork()
    if pid == 0:  # child: the script with the pty as its controlling terminal; never back into the tests
        try:
            os.execve(shutil.which("bash"), ["bash", *argv], environment)
        finally:
            os._exit(127)
    output, waiting, deadline = b"", list(replies), time.monotonic() + timeout
    answered = 0  # where the output stood when the last reply was typed: the next prompt comes after it
    while True:
        if time.monotonic() > deadline:
            os.kill(pid, 9)
            break
        ready, _, _ = select.select([terminal], [], [], 1)
        if not ready:
            continue
        try:
            chunk = os.read(terminal, 4096)
        except OSError:
            break
        if not chunk:
            break
        output += chunk
        if waiting and waiting[0][0] in output[answered:]:
            os.write(terminal, waiting.pop(0)[1].encode() + b"\n")
            answered = len(output)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status), output.decode(errors="replace")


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

    def environment(self, **env):
        return {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                "SERVER_RUNNER_PREFIX": str(self.prefix), "SERVER_RUNNER_SYSTEMCTL": str(self.bin / "systemctl"),
                "SERVER_RUNNER_SKIP_TESTS": "1", "SERVER_RUNNER_OS_RELEASE": str(self.os_release), **env}

    def setup(self, *args, **env):
        # A session of its own has no terminal, like an unattended install, even when the suite runs in one.
        return subprocess.run(["bash", str(self.source / "deploy/setup-new-server.sh"), *args],
                              env=self.environment(**env), capture_output=True, text=True, timeout=300,
                              stdin=subprocess.DEVNULL, start_new_session=True)

    def answers_dir(self):
        return self.prefix / "etc/server-runner/apply"

    def recruiters(self):
        return self.prefix / "etc/server-runner/scout/recruiters.txt"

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
        # Without a terminal the job-search questions are skipped and the way to ask them later is shown.
        self.assertIn("No terminal: the job-search questions are skipped", result.stdout)
        self.assertIn("deploy/job-search-questions.sh", result.stdout)
        self.assertFalse((self.answers_dir() / "answers.md").exists())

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
        # Answers already there are kept and not asked again, so the key is the only question.
        self.answers_dir().mkdir(parents=True)
        (self.answers_dir() / "answers.md").write_text("my own answers\n", encoding="utf-8")
        code, text = run_in_terminal([str(self.source / "deploy/setup-new-server.sh")], self.environment(),
                                     [(b"DeepSeek API key", KEY)])
        self.assertEqual(code, 0, text[-2000:])
        self.assertNotIn(KEY, text)
        self.assertEqual(self.stored_key().read_text(encoding="utf-8"), KEY + "\n")
        self.assertIn("Keeping your job-search answers", text)
        self.assertEqual((self.answers_dir() / "answers.md").read_text(encoding="utf-8"), "my own answers\n")
        self.assertFalse((self.answers_dir() / "dou-searches.txt").exists())

    def test_a_new_server_on_a_terminal_asks_where_and_how_to_look_for_jobs(self):
        code, text = run_in_terminal([str(self.source / "deploy/setup-new-server.sh"),
                                      "--deepseek-key-file", str(self.key_file)], self.environment(),
                                     JOB_SEARCH_REPLIES)
        self.assertEqual(code, 0, text[-3000:])
        answers = self.answers_dir() / "answers.md"
        self.assertEqual(answers.read_text(encoding="utf-8"), EXPECTED_ANSWERS)
        self.assertEqual(answers.stat().st_mode & 0o777, 0o600)
        searches = self.answers_dir() / "dou-searches.txt"
        self.assertEqual(searches.read_text(encoding="utf-8").splitlines()[1:],
                         ["Python", "C#", "https://jobs.dou.ua/vacancies/?category=Python"])
        self.assertEqual(searches.stat().st_mode & 0o777, 0o600)
        self.assertIn(f"chown server-runner:server-runner {answers}", self.calls())
        self.assertIn(f"chown server-runner:server-runner {searches}", self.calls())
        chosen = self.answers_dir() / "company-search.txt"
        self.assertEqual(chosen.read_text(encoding="utf-8").splitlines()[1:], EXPECTED_COMPANIES)
        self.assertEqual(chosen.stat().st_mode & 0o777, 0o600)
        self.assertIn(f"chown server-runner:server-runner {chosen}", self.calls())
        self.assertEqual(self.recruiters().read_text(encoding="utf-8").splitlines()[1:], EXPECTED_RECRUITERS)
        self.assertEqual(self.recruiters().stat().st_mode & 0o777, 0o600)
        self.assertIn(f"chown server-runner:server-runner {self.recruiters()}", self.calls())
        self.assertIn(f"Recruiters, for {self.recruiters()}", text)
        # The summary names the files where they are installed, never the setup's scratch folder.
        self.assertIn(f"Your answers for {answers}", text)
        self.assertNotIn("server-runner-setup.", text)
        self.assertIn("add your salary expectations and notice period", text)

    def test_a_terminal_install_can_leave_the_questions_for_later(self):
        code, text = run_in_terminal([str(self.source / "deploy/setup-new-server.sh"), "--skip-job-search",
                                      "--deepseek-key-file", str(self.key_file)], self.environment(), [])
        self.assertEqual(code, 0, text[-3000:])
        self.assertIn("The job-search questions are skipped (--skip-job-search)", text)
        self.assertFalse((self.answers_dir() / "answers.md").exists())

    def test_the_questions_alone_keep_the_previous_answers_and_ask_again_for_a_required_one(self):
        self.stub("id", STUB)  # the server-runner user exists
        self.answers_dir().mkdir(parents=True)
        old = ("# Answers for application forms (the model uses only these facts plus the CV)\n\n"
               "## WORK AUTHORIZATION\n- Lives in Porto.\n\n## Salary expectations\n- EU market: 5000.\n\n"
               "## Level\n- Senior.\n\n## Level of English\n- C1.\n\n## Priority (most wanted first)\n1. office\n")
        (self.answers_dir() / "answers.md").write_text(old, encoding="utf-8")
        (self.answers_dir() / "dou-searches.txt").write_text("Java\n", encoding="utf-8")
        self.recruiters().parent.mkdir()
        self.recruiters().write_text("priority: Spain\n", encoding="utf-8")
        replies = [(b"Where do you live?", "   "), (b"An answer is needed", "Lisbon, Portugal"),
                   *JOB_SEARCH_REPLIES[1:-1], (b"Languages besides English", "Portugal pt, Spanish"),
                   (b"needs its two-letter language code", "Portugal pt")]
        code, text = run_in_terminal([str(self.source / "deploy/job-search-questions.sh")], self.environment(),
                                     replies)
        self.assertEqual(code, 0, text[-3000:])
        # Sections the questions do not cover stay; the ones they cover are replaced.
        self.assertEqual((self.answers_dir() / "answers.md").read_text(encoding="utf-8"),
                         EXPECTED_ANSWERS + "\n## Salary expectations\n- EU market: 5000.\n\n## Level of English\n- C1.\n")
        self.assertIn("Carried over from your earlier answers: Salary expectations, Level of English", text)
        self.assertIn("keep the priority they were given", text)
        backups = list(self.answers_dir().glob("answers.md.bak-*"))
        self.assertEqual([path.read_text(encoding="utf-8") for path in backups], [old])
        self.assertEqual([path.read_text(encoding="utf-8") for path in self.answers_dir().glob("dou-searches.txt.bak-*")],
                         ["Java\n"])
        self.assertEqual(self.recruiters().read_text(encoding="utf-8").splitlines()[1:], EXPECTED_RECRUITERS)
        self.assertEqual(self.recruiters().stat().st_mode & 0o777, 0o600)
        self.assertEqual([path.read_text(encoding="utf-8") for path in self.recruiters().parent.glob("recruiters.txt.bak-*")],
                         ["priority: Spain\n"])
        for folder in (self.answers_dir(), self.recruiters().parent):
            self.assertEqual(sorted(path.name for path in folder.iterdir() if path.name.startswith(".")), [])

    def test_hand_written_answers_are_kept_as_the_backup_and_not_merged(self):
        # Their own location or work-permit lines could contradict the new answers.
        self.stub("id", STUB)
        self.answers_dir().mkdir(parents=True)
        old = "# My answers\n\n## Location\n- Right to work in Romania and the EU.\n\n## Salary\n- 6000.\n"
        (self.answers_dir() / "answers.md").write_text(old, encoding="utf-8")
        code, text = run_in_terminal([str(self.source / "deploy/job-search-questions.sh")], self.environment(),
                                     JOB_SEARCH_REPLIES)
        self.assertEqual(code, 0, text[-3000:])
        self.assertEqual((self.answers_dir() / "answers.md").read_text(encoding="utf-8"), EXPECTED_ANSWERS)
        self.assertEqual([path.read_text(encoding="utf-8") for path in self.answers_dir().glob("answers.md.bak-*")],
                         [old])
        self.assertIn("Add your salary expectations and notice period", text)

    def test_the_questions_alone_need_the_server_runner_user(self):
        code, text = run_in_terminal([str(self.source / "deploy/job-search-questions.sh")], self.environment(), [])
        self.assertEqual(code, 1, text[-3000:])
        self.assertIn("run deploy/setup-new-server.sh", text)
        self.assertFalse(self.answers_dir().exists())

    def test_empty_optional_answers_leave_their_lines_out_and_text_is_written_as_typed(self):
        typed = {b"Where do you live?": 'Sao Paulo, "Brazil" 100% \\n -e $(id) `id`',
                 b"right to work": "Brazil", b"Priority": " ; ;", b"DOU searches": " , ,"}
        # A searches answer of separators only is asked again. No regions: the questions about companies end.
        typed[b"straight to companies"] = typed[b"recruiters go first"] = "no"
        asked = [(prompt, typed.get(prompt, "")) for prompt, _ in JOB_SEARCH_REPLIES[:9] + JOB_SEARCH_REPLIES[-2:]]
        replies = [*asked[:8], (b"An answer is needed", "-n, %s"), *asked[8:]]
        (self.base / "answers").mkdir()
        (self.base / "answers/company-search.txt").write_text("regions: ua\nmain: Java\n", encoding="utf-8")
        code, text = run_in_terminal([str(self.source / "deploy/job-search-questions.sh"),
                                      "--into", str(self.base / "answers")], self.environment(), replies)
        self.assertEqual(code, 0, text[-3000:])
        written = (self.base / "answers/answers.md").read_text(encoding="utf-8")
        self.assertIn('- Lives in Sao Paulo, "Brazil" 100% \\n -e $(id) `id`.\n', written)
        self.assertIn("- Work formats that fit: remote, hybrid and office.", written)
        self.assertIn("- Apply only where the facts above allow work", written)
        for left_out in ("Not a fit", "## Level", "## Priority"):
            self.assertNotIn(left_out, written)
        self.assertEqual((self.base / "answers/dou-searches.txt").read_text(encoding="utf-8").splitlines()[1:],
                         ["-n", "%s"])
        self.assertNotIn("keep the priority they were given", text)
        # "No" to companies also takes the earlier settings away, so nothing goes out any more.
        self.assertFalse((self.base / "answers/company-search.txt").exists())
        self.assertEqual(len(list((self.base / "answers").glob("company-search.txt.bak-*"))), 1)
        self.assertEqual((self.base / "scout/recruiters.txt").read_text(encoding="utf-8").splitlines()[1:],
                         ["priority: ", "notes: "])

    def test_enter_at_both_questions_about_recruiters_keeps_their_file(self):
        (self.base / "scout").mkdir()
        (self.base / "scout/recruiters.txt").write_text("priority: Spain\n", encoding="utf-8")
        code, text = run_in_terminal([str(self.source / "deploy/job-search-questions.sh"),
                                      "--into", str(self.base / "answers")], self.environment(),
                                     [*JOB_SEARCH_REPLIES[:-2], (b"recruiters go first", ""), (b"Languages besides", "")])
        self.assertEqual(code, 0, text[-3000:])
        self.assertEqual([(path.name, path.read_text(encoding="utf-8")) for path in (self.base / "scout").iterdir()],
                         [("recruiters.txt", "priority: Spain\n")])
        self.assertIn("Your recruiters.txt stays as it is", text)
        self.assertNotIn("Recruiters, for", text)

    def test_the_questions_need_a_terminal(self):
        result = subprocess.run(["bash", str(self.source / "deploy/job-search-questions.sh")],
                                env=self.environment(), capture_output=True, text=True, timeout=60,
                                stdin=subprocess.DEVNULL, start_new_session=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("no terminal", result.stderr)
        self.assertFalse(self.answers_dir().exists())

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
                    patch("runner.scout.cli.ensure_search_profile", return_value="configured"), \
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


class DesktopAppsTest(unittest.TestCase):
    """The desktop runs only what the jobs need: any of its processes ending stops the whole desktop."""

    def test_the_desktop_starts_no_chatgpt_app(self):
        self.assertNotIn("chatgpt", DESKTOP.read_text(encoding="utf-8").lower())

    def test_every_waited_process_is_one_the_jobs_need(self):
        text = DESKTOP.read_text(encoding="utf-8")
        self.assertEqual(text.count('pids+=("$!")'), 5)
        for command in ("\nXvfb ", "\nopenbox ", "\nx11vnc ", "websockify_init", "\ngoogle-chrome-stable "):
            self.assertIn(command, text)


if __name__ == "__main__":
    unittest.main()
