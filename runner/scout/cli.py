import argparse
import contextlib
import json
import os
import sqlite3
from datetime import date
from pathlib import Path

from runner.scout.scout_codex import discover as discover_with_codex
from runner.scout.scout_deepseek import discover as discover_with_deepseek
from runner.scout.scout_demo import demo_candidates, serve_demo
from runner.scout.scout_harvest import discover as discover_profiles
from runner.scout.invite_store import InviteStore
from runner.scout.scout_linkedin import BLOCKED_EXIT, WEEKLY_LIMIT, run as run_invites
from runner.scout.scout_store import ScoutStore
from runner.scout.search_profile import ensure as ensure_search_profile


# Repository root: local runs keep their data next to the checkout, as before the move.
ROOT = Path(__file__).resolve().parents[2]
LIVE_DB = ROOT / "data" / "scout.sqlite3"
DEMO_DB = ROOT / "data" / "demo.sqlite3"
DEFAULT_DEMO_PORT = 8765


DERIVED_ENV = "SERVER_RUNNER_SCOUT_DERIVED"


@contextlib.contextmanager
def own_search(database: Path, profile: str, key_file: Path | None):
    """Search by the user's profile, not by the author's built-in queries (runner/scout/search_profile.py).

    The derived settings sit next to the database; the variable is restored afterwards.
    """
    saved = os.environ.get(DERIVED_ENV)
    if not saved:
        os.environ[DERIVED_ENV] = str(database.parent / "derived")
    try:
        ensure_search_profile(profile, key_file)
        yield
    finally:
        if saved is None:
            os.environ.pop(DERIVED_ENV, None)
        else:
            os.environ[DERIVED_ENV] = saved


def main(argv=None):
    parser = argparse.ArgumentParser(prog="server_runner.py scout", description="Find and cache relevant recruiters from public sources.")
    parser.add_argument("--db", type=Path, help="Use a specified SQLite file")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Search for recruiters and save a new shortlist when due")
    run.add_argument("--profile", type=Path, required=True, help="UTF-8 search brief")
    run.add_argument("--provider", choices=("deepseek", "codex"), help="Search provider (default: deepseek)")
    run.add_argument("--mode", choices=("brief", "profiles"), default="brief",
                     help="brief: job listings with hiring evidence; profiles: LinkedIn recruiter profiles")
    search_auth = run.add_mutually_exclusive_group()
    search_auth.add_argument("--deepseek-key-file", type=Path, help="File containing a DeepSeek API key")
    search_auth.add_argument("--codex", help="Use the specified Codex CLI executable")
    commands.add_parser("list", help="Show saved shortlists as JSON")
    invite = commands.add_parser("invite", help="Send LinkedIn invitations from the logged-in browser session")
    invite.add_argument("--profile", type=Path, required=True, help="UTF-8 search brief")
    invite.add_argument("--limit", type=int, default=20, help="Maximum invitations in this run")
    invite.add_argument("--dry-run", action="store_true", help="Only list candidates, never click Connect")
    invite.add_argument("--no-pause", action="store_true", help="Skip the random pause between invitations")
    invite.add_argument("--force", action="store_true", help="Run even when the previous run is too recent")
    invite.add_argument("--deepseek-key-file", type=Path,
                        help="DeepSeek API key, used to derive the search from the profile without queries.txt")
    invite.add_argument("--weekly-limit", type=int, default=WEEKLY_LIMIT,
                        help="Maximum invitations per calendar week from Monday, also with --force (default: %(default)s)")
    commands.add_parser("demo-seed", help="Save a batch of synthetic profiles")
    browser = commands.add_parser("demo-serve", help="Open a loopback-only test page for simulated invitations")
    browser.add_argument("--port", type=int, default=DEFAULT_DEMO_PORT)
    args = parser.parse_args(argv)
    today = date.today()
    try:
        if args.command == "invite":
            profile = args.profile.read_text(encoding="utf-8-sig").strip()
            if not profile:
                raise ValueError("The search brief is empty")
            invite_store = InviteStore((args.db or LIVE_DB).parent / "invites.sqlite3")
            with own_search(args.db or LIVE_DB, profile, args.deepseek_key_file):
                result = run_invites(
                    invite_store, profile,
                    limit=max(1, args.limit), dry_run=args.dry_run, pause=not args.no_pause,
                    force=args.force, weekly_limit=max(0, args.weekly_limit),
                )
            print(json.dumps(result, ensure_ascii=True, indent=2))
            return BLOCKED_EXIT if result.get("status") in ("blocked", "no_candidates") else 0
        default_database = DEMO_DB if args.command.startswith("demo-") else LIVE_DB
        store = ScoutStore(args.db or default_database)
        if args.command == "list":
            result = store.records()
        elif args.command == "demo-serve":
            serve_demo(store, args.port)
            return
        elif not store.is_due(today):
            result = {"status": "not_due", "added": 0}
        else:
            if args.command == "demo-seed":
                candidates = demo_candidates()
            else:
                profile = args.profile.read_text(encoding="utf-8-sig").strip()
                if not profile:
                    raise ValueError("The search brief is empty")
                seen = [row["profile_url"] for row in store.records()]
                provider = args.provider or ("codex" if args.codex else "deepseek")
                if args.mode == "profiles":
                    if provider != "deepseek":
                        raise ValueError("--mode profiles requires the DeepSeek provider.")
                    with own_search(args.db or LIVE_DB, profile, args.deepseek_key_file):
                        candidates = discover_profiles(args.deepseek_key_file, profile, seen)
                elif provider == "codex":
                    if args.deepseek_key_file is not None:
                        raise ValueError("--deepseek-key-file requires the DeepSeek provider.")
                    candidates = discover_with_codex(args.codex or "codex", profile, seen)
                else:
                    if args.codex is not None:
                        raise ValueError("--codex requires the Codex provider.")
                    candidates = discover_with_deepseek(args.deepseek_key_file, profile, seen)
            added = store.add_batch(candidates, today)
            result = {"status": "prepared" if added else "no_new_profiles", "added": len(added)}
        print(json.dumps(result, ensure_ascii=True, indent=2))
    except KeyboardInterrupt:
        return
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"server-runner scout: {error}\n")


if __name__ == "__main__":
    main()
