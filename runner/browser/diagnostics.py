"""Save what the browser showed when a LinkedIn step failed: a screenshot, the page HTML and its URL.

The saved pages hold the account's own LinkedIn data, so they stay in the job's private data
directory (created 0700) and only a bounded number is kept. Saving never raises into the job.
"""

import os
import re
import sys
import time
from pathlib import Path

# Captures one run may save: a run that fails on every profile must not fill the disk.
PER_RUN = 5
# Captures kept in the directory across runs; the oldest are removed first.
KEEP = 60
SUFFIXES = (".png", ".html", ".txt")


def _log(message: str) -> None:
    print(f"diagnostics: {message}", file=sys.stderr, flush=True)


class Recorder:
    def __init__(self, job: str, directory: Path, *, per_run: int = PER_RUN, keep: int = KEEP):
        self.job = job
        self.directory = Path(directory)
        self.per_run = per_run
        self.keep = keep
        self.saved: list[Path] = []

    def capture(self, session, reason: str) -> Path | None:
        """Save the current page; return the common path stem of the saved files, or None."""
        if len(self.saved) >= self.per_run:
            return None
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            label = re.sub(r"[^a-z0-9_]+", "-", f"{self.job}-{reason}".casefold()).strip("-")
            stem = self.directory / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{len(self.saved) + 1}-{label}"
        except Exception as error:  # noqa: BLE001 - diagnostics must never stop the job
            _log(f"cannot prepare {self.directory}: {error}")
            return None
        url = ""
        reachable = True
        try:
            url = str(session.evaluate("location.href") or "")
        except Exception as error:  # noqa: BLE001
            # Reading the URL cannot fail in the page itself: the browser is gone or hung, and every
            # further call would only wait out its own DevTools timeout before failing the same way.
            reachable = False
            _log(f"no URL, browser not answering: {error}")
        try:
            stem.with_suffix(".txt").write_text(f"{reason}\n{url}\n", encoding="utf-8")
        except Exception as error:  # noqa: BLE001
            _log(f"cannot write {stem}.txt: {error}")
            return None
        if reachable:
            try:
                html = session.evaluate("document.documentElement ? document.documentElement.outerHTML : ''")
                stem.with_suffix(".html").write_text(str(html or ""), encoding="utf-8")
            except Exception as error:  # noqa: BLE001
                _log(f"no HTML: {error}")
            try:
                session.screenshot(str(stem.with_suffix(".png")))
            except Exception as error:  # noqa: BLE001
                _log(f"no screenshot: {error}")
        self.saved.append(stem)
        _log(f"saved {stem.name} ({reason})")
        self.prune()
        return stem

    def prune(self) -> None:
        try:
            stems = sorted({path.with_suffix("") for path in self.directory.iterdir()
                            if path.suffix in SUFFIXES and path.is_file()},
                           key=lambda stem: stem.name)
        except Exception as error:  # noqa: BLE001
            _log(f"cannot list {self.directory}: {error}")
            return
        # Names start with a sortable timestamp, so name order is age order.
        for stem in stems[:max(0, len(stems) - self.keep)]:
            for suffix in SUFFIXES:
                try:
                    stem.with_suffix(suffix).unlink(missing_ok=True)
                except Exception as error:  # noqa: BLE001
                    _log(f"cannot remove {stem.name}{suffix}: {error}")
