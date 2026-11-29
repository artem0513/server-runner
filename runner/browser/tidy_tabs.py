"""Keep the shared browser tidy: one LinkedIn tab, everything else closed.

Closing the last page kills Chrome, so this always leaves exactly one tab open and
prefers the LinkedIn one. Run it before any job that drives the browser.
"""

import json
import sys
import time
import urllib.request

from runner.browser.linkedin_page import LINKEDIN_DOMAIN

CDP = "http://127.0.0.1:9222"
# The browser starts together with the job that needs it; Chrome opens its DevTools port a few
# seconds after the desktop comes up, slower on a busy small server.
BROWSER_WAIT_SECONDS = 90


def pages() -> list[dict]:
    with urllib.request.urlopen(f"{CDP}/json/list", timeout=10) as response:
        return [tab for tab in json.load(response) if tab.get("type") == "page"]


def close(target_id: str) -> None:
    request = urllib.request.Request(f"{CDP}/json/close/{target_id}", method="PUT")
    urllib.request.urlopen(request, timeout=10).read()


def wait_for_pages(timeout: float | None = None, pause: float = 1.0) -> list[dict]:
    """The browser's page targets once DevTools answers; the last error after the timeout."""
    deadline = time.monotonic() + (BROWSER_WAIT_SECONDS if timeout is None else timeout)
    while True:
        try:
            return pages()
        except Exception:  # noqa: BLE001 - not up yet
            if time.monotonic() >= deadline:
                raise
            time.sleep(pause)


def main(argv=None) -> int:
    try:
        tabs = wait_for_pages()
    except Exception as error:  # noqa: BLE001 - a missing browser is the job's problem, not ours
        print(f"tidy-tabs: browser is not reachable ({error})", file=sys.stderr)
        return 0
    if not tabs:
        print("tidy-tabs: no page targets", file=sys.stderr)
        return 0
    linkedin = [tab for tab in tabs if LINKEDIN_DOMAIN in (tab.get("url") or "")]
    keep = (linkedin or tabs)[0]
    closed = 0
    for tab in tabs:
        if tab["id"] == keep["id"]:
            continue
        try:
            close(tab["id"])
            closed += 1
        except Exception as error:  # noqa: BLE001 - a tab that vanished is fine
            print(f"tidy-tabs: could not close {tab['id'][:8]}: {error}", file=sys.stderr)
    if not linkedin:
        # After a browser restart the only tab is the new-tab page: turn it into LinkedIn.
        try:
            from runner.browser import cdp
            from runner.browser import linkedin_page as page

            session = cdp.attach()
            session.navigate(page.FEED_URL)
            session.close()
            keep["url"] = page.FEED_URL
        except Exception as error:  # noqa: BLE001 - navigation is a nicety, not a requirement
            print(f"tidy-tabs: could not open LinkedIn ({error})", file=sys.stderr)
    print(f"tidy-tabs: kept {keep.get('url', '')[:70]}, closed {closed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
