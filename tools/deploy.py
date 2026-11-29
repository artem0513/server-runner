"""Install the committed HEAD on the server and verify what was installed.

    python -B tools/deploy.py USER@HOST --key PATH [--check] [--allow-unpushed]

The revision travels as `git archive HEAD` over SSH into a temporary directory on the host, where
deploy/install-revision.sh of that same revision runs its test suite, refuses while a job or the
browser lock is busy, swaps /opt/server-runner, installs the units and checks every installed file
against the archive. The temporary directory is removed afterwards. A dirty working tree is refused,
and so is a HEAD that is not on origin/main unless --allow-unpushed is given. --check stops on the
host before anything is changed.
"""
import argparse
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REMOTE = ("set -e; d=$(mktemp -d /tmp/server-runner-deploy.XXXXXX); trap 'rm -rf \"$d\"' EXIT; "
          "tar xf - -C \"$d\"; bash \"$d/deploy/install-revision.sh\" \"$d\" {revision} {mode}")
# The host suite includes the headless Chrome page tests; a slow host needs several minutes.
REMOTE_TIMEOUT_SECONDS = 1200
PUBLISHED_BRANCH = "origin/main"


def git(*args, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=check)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("host", help="SSH destination, for example root@host")
    parser.add_argument("--key", required=True, help="SSH private key file")
    parser.add_argument("--check", action="store_true", help="run the tests and checks on the host, change nothing")
    parser.add_argument("--allow-unpushed", action="store_true",
                        help=f"deploy a HEAD that is not on {PUBLISHED_BRANCH}")
    args = parser.parse_args(argv)
    if git("status", "--porcelain").stdout.strip():
        print("DEPLOY FAIL: working tree is dirty; commit before deploying")
        return 1
    revision = git("rev-parse", "HEAD").stdout.decode().strip()
    if not args.allow_unpushed:
        git("fetch", "--quiet", "origin", "main", check=False)
        published = git("merge-base", "--is-ancestor", "HEAD", PUBLISHED_BRANCH, check=False)
        if published.returncode != 0:
            print(f"DEPLOY FAIL: {revision[:12]} is not on {PUBLISHED_BRANCH}; push it or pass --allow-unpushed")
            return 1
    archive = git("archive", "--format=tar", "HEAD").stdout
    ssh = ["ssh", "-i", str(Path(args.key).expanduser()), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", args.host]
    remote = REMOTE.format(revision=shlex.quote(revision), mode="check" if args.check else "install")
    result = subprocess.run(ssh + [remote], input=archive, capture_output=True, timeout=REMOTE_TIMEOUT_SECONDS)
    sys.stdout.write(result.stdout.decode(errors="replace"))
    sys.stdout.write(result.stderr.decode(errors="replace"))
    verb = "checked" if args.check else "deployed"
    print(f"RESULT {'PASS' if result.returncode == 0 else 'FAIL'}: {revision[:12]} {verb} on "
          f"{args.host.split('@')[-1]}, exit {result.returncode}")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
