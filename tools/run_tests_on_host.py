"""Run the committed test suite on a Linux host over SSH (where systemd, fcntl, flock(1) and Chrome live).

    python -B tools/run_tests_on_host.py USER@HOST --key PATH [--self-test]
    python -B -m tools.run_tests_on_host --host=USER@HOST --key=PATH discover -s tests -v

The suite comes from `git archive HEAD` and runs in a fresh temporary directory on the host,
which is removed afterwards; nothing else there is touched. Arguments after the options are
passed to `python3 -B -m unittest` on the host (default: discover -s tests -v), so the second
form names exactly what runs there. A dirty working tree is refused, because the archive would
not be what was tested locally. --self-test adds a failing test to the archive and expects the
remote run to fail.
"""
import argparse
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REMOTE = ("set -e; d=$(mktemp -d /tmp/server-runner-check.XXXXXX); trap 'rm -rf \"$d\"' EXIT; "
          "tar xf - -C \"$d\"; cd \"$d\"; {inject}"
          "echo \"flock: $(command -v flock)\"; python3 --version; "
          "python3 -B -m unittest {unittest}")
INJECT = ("printf 'import unittest\nclass Injected(unittest.TestCase):\n"
          "    def test_injected(self):\n        self.fail(\"injected\")\n' > tests/test_injected.py; ")
DEFAULT_UNITTEST = ("discover", "-s", "tests", "-v")
REMOTE_TIMEOUT_SECONDS = 600


def git(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("target", nargs="?", help="SSH destination, for example root@host")
    parser.add_argument("--host", help="SSH destination, as an option")
    parser.add_argument("--key", required=True, help="SSH private key file")
    parser.add_argument("--self-test", action="store_true", help="inject a failing test and expect a failure")
    args, unittest_args = parser.parse_known_args(argv)
    if args.target is not None and (args.host or args.target == "discover" or args.target.startswith("-")):
        # With --host given, a first positional word belongs to unittest (for example a module name).
        unittest_args = [args.target, *unittest_args]
        args.target = None
    host = args.host or args.target
    if not host:
        parser.error("an SSH destination is required")
    unittest_args = unittest_args or list(DEFAULT_UNITTEST)
    if git("status", "--porcelain").stdout.strip():
        print("FAIL run-tests-on-host: working tree is dirty; commit before running on the host")
        return 1
    head = git("rev-parse", "--short", "HEAD").stdout.decode().strip()
    archive = git("archive", "--format=tar", "HEAD").stdout
    ssh = ["ssh", "-i", str(Path(args.key).expanduser()), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", host]
    remote = REMOTE.format(inject=INJECT if args.self_test else "",
                           unittest=" ".join(shlex.quote(part) for part in unittest_args))
    result = subprocess.run(ssh + [remote], input=archive, capture_output=True, timeout=REMOTE_TIMEOUT_SECONDS)
    sys.stdout.write(result.stdout.decode(errors="replace"))
    sys.stdout.write(result.stderr.decode(errors="replace"))
    if args.self_test:
        ok = result.returncode != 0 and b"test_injected" in result.stderr
        print(f"SELF-TEST {'PASS' if ok else 'FAIL'}: an injected failing test made the host run fail")
        return 0 if ok else 1
    print(f"RESULT {'PASS' if result.returncode == 0 else 'FAIL'}: suite at {head} on {host.split('@')[-1]}, "
          f"exit {result.returncode}")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
