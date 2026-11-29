"""Drive the logged-in LinkedIn session in the server browser: find recruiters and send invitations."""

import random
import sys
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlsplit

from runner.browser import cdp
from runner.browser.lock import browser_lock
from runner.scout.candidates import (
    build_note,
    candidate_from_card,
    excluded_companies,
    rank,
    search_queries,
    stack_terms,
)
from runner.scout.invite_store import WEEKLY_COUNTED, InviteStore


SEARCH_URL = (
    "https://www.linkedin.com/search/results/people/?keywords={keywords}"
    "&network=%5B%22S%22%2C%22O%22%5D&page={page}"
)
# LinkedIn opens the "add a note" dialog for a profile through this endpoint.
# Going there directly makes an invitation independent of the search page that
# the person was found on, which is what breaks when results are paginated.
PRELOAD_URL = "https://www.linkedin.com/preload/search-custom-invite/?vanityName={vanity}"
PAGES_PER_QUERY = 2
# LinkedIn sends a signed-out or challenged session to these paths instead of the page asked for.
SIGNED_OUT_PATHS = ("/login", "/uas/login", "/checkpoint", "/authwall")
# Shown by LinkedIn's weekly-limit window, before the dialog or instead of a sent invitation.
LIMIT_TEXT = "invitation limit"
DIALOG_TEXT = "Add a note to your invitation"
# Exit code of a run stopped by a sign-in page or security check; the unit's
# RestartPreventExitStatus keeps systemd from retrying it until someone signs in.
BLOCKED_EXIT = 3
# Our own weekly ceiling, below LinkedIn's weekly invitation limit (about 100 for an ordinary
# account, not published exactly): reaching LinkedIn's limit window repeatedly risks a restriction.
WEEKLY_LIMIT = 80
WEEK = timedelta(days=7)
PAUSE_BUCKETS = ((0.7, 60, 160), (0.2, 160, 320), (0.1, 320, 600))
QUERY_PAUSE_SECONDS = (8, 25)


def next_pause_seconds(rng: random.Random | None = None) -> float:
    """Pick a human-looking pause: mostly short, sometimes long."""
    generator = rng or random
    roll = generator.random()
    cumulative = 0.0
    for weight, low, high in PAUSE_BUCKETS:
        cumulative += weight
        if roll <= cumulative:
            return generator.uniform(low, high)
    return generator.uniform(PAUSE_BUCKETS[0][1], PAUSE_BUCKETS[0][2])


def cards(session: cdp.Session) -> list[dict]:
    return session.evaluate("""
        (() => {
          const out = [];
          for (const invite of document.querySelectorAll('a[aria-label^="Invite "]')) {
            const href = invite.getAttribute('href') || '';
            const match = href.match(/vanityName=([^&]+)/);
            if (!match) continue;
            let node = invite, card = '';
            for (let i = 0; i < 8 && node; i++) {
              const text = (node.innerText || '').trim();
              if (text.length > 20 && text.length < 500 && /•\\s*(1st|2nd|3rd)/.test(text)) card = text;
              node = node.parentElement;
            }
            if (!card) continue;
            out.push({slug: decodeURIComponent(match[1]), text: card});
          }
          return out;
        })()
    """) or []


class SessionBlocked(RuntimeError):
    """LinkedIn shows a sign-in page or a security check instead of the page asked for."""


def session_blocked(session: cdp.Session) -> bool:
    url = session.evaluate("location.href") or ""
    path = urlsplit(str(url)).path
    return any(path == marker or path.startswith(marker + "/") for marker in SIGNED_OUT_PATHS)


def open_invite_dialog(session: cdp.Session, slug: str) -> bool:
    """Open the invitation dialog for one profile, wherever it was discovered."""
    session.navigate(PRELOAD_URL.format(vanity=quote(slug, safe="")))
    if session_blocked(session):
        return False
    for _ in range(15):
        time.sleep(1.0)
        if session.deep_contains(DIALOG_TEXT):
            return True
    return False


def open_search(session: cdp.Session, query: str, page: int = 1) -> bool:
    session.navigate(SEARCH_URL.format(keywords=quote(query), page=page))
    if session_blocked(session):
        raise SessionBlocked(f"search for {query!r} landed on a sign-in or security page")
    if not session.wait_for("document.querySelectorAll('a[aria-label^=\"Invite \"]').length > 0", timeout=30):
        return False
    for _ in range(3):
        session.evaluate("window.scrollBy(0, 1600)")
        time.sleep(random.uniform(1.2, 2.2))
    return True


def collect(session: cdp.Session, queries: list[str], wanted: int, *, pause: bool = True) -> list[dict]:
    found: dict[str, dict] = {}
    companies = excluded_companies()
    terms = stack_terms()
    failures = 0
    total_steps = len(queries) * PAGES_PER_QUERY
    step = 0
    for query in queries:
        for page in range(1, PAGES_PER_QUERY + 1):
            step += 1
            if len(found) >= wanted:
                return list(found.values())
            try:
                if not open_search(session, query, page):
                    print(f"[{step}/{total_steps}] no results: {query} p{page}", file=sys.stderr, flush=True)
                    continue
                for card in cards(session):
                    candidate = candidate_from_card(card, companies, terms)
                    if candidate is None:
                        continue
                    found.setdefault(candidate["profile_url"], candidate)
                failures = 0
                print(f"[{step}/{total_steps}] {query} p{page} -> {len(found)} candidates",
                      file=sys.stderr, flush=True)
            except (cdp.BrowserError, OSError) as error:
                failures += 1
                print(f"[{step}/{total_steps}] browser problem: {error}", file=sys.stderr, flush=True)
                if failures >= 2:
                    return list(found.values())
                continue
            if pause:
                time.sleep(random.uniform(*QUERY_PAUSE_SECONDS))
    return list(found.values())


def invite(session: cdp.Session, slug: str, note: str = "") -> str:
    if not open_invite_dialog(session, slug):
        if session_blocked(session):
            return "blocked"
        if session.deep_contains(LIMIT_TEXT):
            return "limit_reached"
        return "no_dialog"

    if note and session.dom_click_text("Add a note"):
        time.sleep(2.0)
        area = session.find_node_by_name("textarea")
        if area is not None:
            session.set_value(area, note)
            time.sleep(random.uniform(1.0, 2.0))
            if not session.dom_click_text("Send"):
                return "no_send_button"
        elif not session.dom_click_text("Send without a note"):
            return "no_send_button"
    elif not session.dom_click_text("Send without a note") and not session.dom_click_text("Send"):
        return "no_send_button"

    for _ in range(12):
        time.sleep(1.5)
        if not session.deep_contains(DIALOG_TEXT):
            break
    # A closed dialog alone proves nothing: the limit window or a sign-in page also replace it.
    if session_blocked(session):
        return "blocked"
    if session.deep_contains(LIMIT_TEXT):
        return "limit_reached"
    if session.deep_contains(DIALOG_TEXT):
        return "unconfirmed"
    return "sent"


def run(
    store: InviteStore,
    profile_text: str,
    *,
    limit: int,
    dry_run: bool = False,
    pause: bool = True,
    force: bool = False,
    note_template: str = "",
    today: date | None = None,
    weekly_limit: int = WEEKLY_LIMIT,
    now: datetime | None = None,
) -> dict:
    current_day = today or date.today()
    week_left = weekly_limit

    def held_back() -> dict | None:
        """The not_due or weekly_limit answer, or None when this run may send (dry runs never send)."""
        nonlocal limit, week_left
        if dry_run:
            return None
        if not force and not store.is_due(current_day):
            return {"status": "not_due", "sent": 0, "last_run": str(store.last_run())}
        week_sent = store.sent_since((now or datetime.now().astimezone()) - WEEK)
        remaining = weekly_limit - week_sent
        if remaining <= 0:
            # Not a run: the next scheduled one tries again once older invitations leave the window.
            return {"status": "weekly_limit", "sent": 0, "week_sent": week_sent, "weekly_limit": weekly_limit}
        limit = min(limit, remaining)
        week_left = remaining
        return None

    answer = held_back()
    if answer:
        return answer
    # Manual runs (--force, --dry-run) wait for the scheduled jobs exactly like the units do.
    with browser_lock():
        # Ask again under the lock: a run that waited here may find that the one before it sent today.
        answer = held_back()
        if answer:
            return answer
        session = cdp.attach()
        try:
            session.call("Page.enable")
            session.call("Runtime.enable")
            attempted = store.attempted()
            try:
                found = collect(session, search_queries(profile_text), limit * 4, pause=not dry_run)
            except SessionBlocked as error:
                print(f"session blocked: {error}", file=sys.stderr, flush=True)
                return {"status": "blocked", "sent": 0, "results": []}
            candidates = [person for person in found if person["profile_url"] not in attempted]
            ordered = rank(candidates)
            results = []
            sent = 0
            # Sent and unconfirmed attempts of this run, against what the weekly cap leaves.
            counted = 0
            for person in ordered:
                if sent >= limit or (not dry_run and counted >= week_left):
                    break
                if dry_run:
                    results.append({
                        "name": person["name"], "tier": person["tier"], "stack": person["stack"],
                        "headline": person["headline"], "location": person["location"],
                        "hiring": person["hiring"], "outcome": "candidate",
                        "note": build_note(person, note_template) if person["hiring"] else "",
                    })
                    sent += 1
                    continue
                note = build_note(person, note_template) if person["hiring"] else ""
                try:
                    outcome = invite(session, person["slug"], note)
                except (cdp.BrowserError, OSError) as error:
                    print(f"browser problem during invite: {error}", file=sys.stderr, flush=True)
                    store.record(person, "browser_error", note)
                    results.append({
                        "name": person["name"], "tier": person["tier"], "stack": person["stack"],
                        "headline": person["headline"], "location": person["location"],
                        "hiring": person["hiring"], "note": note, "outcome": "browser_error",
                    })
                    return {"status": "browser_error", "sent": sent, "results": results}
                store.record(person, outcome, note)
                if outcome in WEEKLY_COUNTED:
                    counted += 1
                results.append({
                    "name": person["name"], "tier": person["tier"], "stack": person["stack"],
                    "headline": person["headline"], "location": person["location"],
                    "hiring": person["hiring"], "note": note, "outcome": outcome,
                })
                if outcome == "sent":
                    sent += 1
                    if sent == 1:
                        # Count the run as soon as anything went out: a limit, an error, a crash or a
                        # systemd restart later in this run must not start a second batch.
                        store.mark_run(current_day)
                if outcome in ("limit_reached", "blocked"):
                    return {"status": outcome, "sent": sent, "results": results}
                if sent < limit and pause and outcome == "sent":
                    time.sleep(next_pause_seconds())
            return {"status": "ok", "sent": sent, "dry_run": dry_run, "results": results}
        finally:
            session.close()
