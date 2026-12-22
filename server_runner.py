"""Entry point for every server job.

  server_runner.py scout ...      recruiter search and LinkedIn invitations
  server_runner.py post ...       LinkedIn technical posts and their metrics
  server_runner.py apply ...      job applications on DOU and to chosen companies
  server_runner.py tidy-tabs      leave one LinkedIn tab in the shared browser
"""

import sys
from importlib import import_module

# Imported only when used: the poster needs requests and Pillow, the scout does not.
COMMANDS = {
    "scout": ("runner.scout.cli", "Find recruiters and send LinkedIn invitations"),
    "post": ("runner.poster.poster", "Write, publish and measure LinkedIn posts"),
    "apply": ("runner.apply.jobs", "Apply to vacancies on DOU and on employers' sites"),
    "tidy-tabs": ("runner.browser.tidy_tabs", "Keep one LinkedIn tab in the shared browser"),
}
USAGE_EXIT = 2


def usage() -> str:
    lines = ["usage: server_runner.py {" + ",".join(COMMANDS) + "} ...", ""]
    lines += [f"  {name:<10} {summary}" for name, (_, summary) in COMMANDS.items()]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in COMMANDS:
        if argv and argv[0] in ("-h", "--help"):
            sys.stdout.write(usage())
            return 0
        sys.stderr.write(usage())
        return USAGE_EXIT
    command, rest = argv[0], argv[1:]
    module = import_module(COMMANDS[command][0])
    result = module.main(rest)
    return result if isinstance(result, int) else 0


if __name__ == "__main__":
    raise SystemExit(main())
