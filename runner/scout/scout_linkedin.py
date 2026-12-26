"""Drive the logged-in LinkedIn session in the server browser: find recruiters and send invitations."""

import json
import random
import sys
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlsplit

from runner.browser import cdp
from runner.browser import linkedin_page as page
from runner.browser.diagnostics import Recorder
from runner.browser.lock import browser_lock
from runner.scout.candidates import (
    NOTE_REPEAT_DAYS,
    build_note,
    wants_note,
    note_template_of,
    remember_note,
    candidate_from_card,
    excluded_companies,
    rank,
    search_queries,
    stack_terms,
)
from runner.scout.invite_store import WEEKLY_COUNTED, InviteStore


PAGES_PER_QUERY = 2
# Page 1 of a query is read every run: new recruiters appear there first. The other page moves one
# page deeper each run (2, 3, ... DEEPEST_PAGE, then 2 again), so a query whose first pages hold only
# people already invited ("Pending") still finds new ones without more searches per run.
FIRST_DEEP_PAGE = 2
# Ten pages keep the cycle short: at one run every two days a query comes back to page 2 in under
# three weeks, when new recruiters have joined its first pages again.
DEEPEST_PAGE = 10
# Invite outcomes after which the page is saved for diagnosis: LinkedIn may have changed it.
DIAGNOSED_OUTCOMES = ("no_dialog", "no_send_button", "unconfirmed")
# Empty search pages saved per run; the same layout change usually empties every query.
SEARCH_CAPTURES = 2
# Exit code of a run stopped by a sign-in page or security check; the unit's
# RestartPreventExitStatus keeps systemd from retrying it until someone signs in.
BLOCKED_EXIT = 3
# Our own weekly ceiling, below LinkedIn's weekly invitation limit (about 100 for an ordinary
# account, not published exactly): reaching LinkedIn's limit window repeatedly risks a restriction.
WEEKLY_LIMIT = 80


def week_start(moment: datetime) -> datetime:
    """Monday 00:00 of the moment's calendar week, in the server's local time zone.

    The owner observes LinkedIn's weekly invitation limit restart on Mondays (LinkedIn does not
    publish it), so our own ceiling counts per calendar week from Monday, not over a rolling 7 days.
    The Monday is found on the local calendar and gets its own UTC offset, so a clock change on
    Sunday does not shift the start by an hour.
    """
    local = moment.astimezone().replace(tzinfo=None)
    monday = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=local.weekday())
    return monday.astimezone()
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
          const degreePattern = new RegExp(%(degree)s, 'g');
          const slugOf = (href) => ((href || '').match(new RegExp(%(slug_pattern)s)) || [])[1];
          const slugsIn = (node) => {
            const seen = [];
            for (const link of node.querySelectorAll(%(profile)s)) {
              const slug = slugOf(link.getAttribute('href'));
              if (slug && !seen.includes(slug)) seen.push(slug);
            }
            return seen;
          };
          const inviteSlugsIn = (node) => {
            const seen = [];
            for (const link of node.querySelectorAll(%(link)s)) {
              const match = (link.getAttribute('href') || '').match(new RegExp('[?&]' + %(param)s + '=([^&]+)'));
              const slug = match && match[1];
              if (slug && !seen.includes(slug)) seen.push(slug);
            }
            return seen;
          };
          for (const invite of document.querySelectorAll(%(link)s)) {
            const card = invite.closest(%(profile)s);
            const owner = card && slugOf(card.getAttribute('href'));
            if (owner) {
              const whole = (card.innerText || '').trim();
              if ((whole.match(degreePattern) || []).length === 1) {
                out.push({slug: decodeURIComponent(owner), text: whole});
              }
              continue;
            }
            let node = invite, text = '', holder = null;
            for (let i = 0; i < 8 && node; i++) {
              const inner = (node.innerText || '').trim();
              const degrees = (inner.match(degreePattern) || []).length;
              const slugs = slugsIn(node);
              // Climbing into an ancestor that holds another person would mix two cards.
              if (degrees > 1 || slugs.length > 1 || inviteSlugsIn(node).length > 1) break;
              if (inner.length > 20 && inner.length < 500 && degrees === 1) {
                text = inner;
                holder = node;
              }
              node = node.parentElement;
            }
            if (!text || !holder) continue;
            const slugs = slugsIn(holder);
            const fromInvite = ((invite.getAttribute('href') || '').match(
                new RegExp('[?&]' + %(param)s + '=([^&]+)')) || [])[1];
            const slug = fromInvite || slugs[0];
            if (!slug) continue;
            out.push({slug: decodeURIComponent(slug), text: text});
          }
          return out;
        })()
    """ % {"link": json.dumps(page.INVITE_LINK), "profile": json.dumps(page.PROFILE_LINK), "degree": json.dumps(page.DEGREE_PATTERN),
           "slug_pattern": json.dumps(r"/in/([^/?#]+)"), "param": json.dumps(page.INVITE_SLUG_PARAM)}) or []


class SessionBlocked(RuntimeError):
    """LinkedIn shows a sign-in page or a security check instead of the page asked for."""


def session_blocked(session: cdp.Session) -> bool:
    url = session.evaluate("location.href") or ""
    path = urlsplit(str(url)).path
    return any(path == marker or path.startswith(marker + "/") for marker in page.SIGNED_OUT_PATHS)


def open_invite_dialog(session: cdp.Session, slug: str) -> bool:
    """Open the invitation dialog for one profile, wherever it was discovered."""
    session.navigate(page.PRELOAD_URL.format(vanity=quote(slug, safe="")))
    if session_blocked(session):
        return False
    for _ in range(15):
        time.sleep(1.0)
        if session.deep_contains(page.INVITE_DIALOG_TEXT):
            return True
    return False


def open_search(session: cdp.Session, query: str, page_number: int = 1) -> bool:
    session.navigate(page.SEARCH_URL.format(keywords=quote(query), page=page_number))
    if session_blocked(session):
        raise SessionBlocked(f"search for {query!r} landed on a sign-in or security page")
    if not session.wait_for(f"document.querySelectorAll({json.dumps(page.INVITE_LINK)}).length > 0", timeout=30):
        return False
    for _ in range(3):
        session.evaluate("window.scrollBy(0, 1600)")
        time.sleep(random.uniform(1.2, 2.2))
    return True


def has_people(session: cdp.Session) -> bool:
    """The results page shows people, even if none of them can still be invited."""
    return session.evaluate(
        f"document.querySelectorAll({json.dumps(page.RESULT_PROFILE_LINK)}).length > 0") is True


def next_deep_page(deep: int, deep_page_had_people: bool) -> int:
    if not deep_page_had_people or deep >= DEEPEST_PAGE:
        return FIRST_DEEP_PAGE
    return deep + 1


def collect(session: cdp.Session, queries: list[str], wanted: int, *, pause: bool = True,
            recorder: Recorder | None = None, store: InviteStore | None = None,
            advance: bool = True) -> list[dict]:
    """Candidates from the search pages. `advance` moves each query's deep page on (not in a dry run)."""
    found: dict[str, dict] = {}
    companies = excluded_companies()
    terms = stack_terms()
    failures = 0
    # Pages that showed people but no Invite link: everyone there was invited before, or LinkedIn
    # changed the Invite link. A run where every page looks like that is saved once for diagnosis.
    without_invite = 0
    total_steps = len(queries) * PAGES_PER_QUERY
    step = 0

    def move_on(query: str, deep: int, had_people: bool) -> None:
        if store is not None and advance:
            store.set_deep_page(query, next_deep_page(deep, had_people))

    def finish() -> list[dict]:
        if not found and without_invite and recorder is not None:
            recorder.capture(session, "search-no-invite-links")
        return list(found.values())

    for query in queries:
        deep = store.deep_page(query, FIRST_DEEP_PAGE) if store is not None else FIRST_DEEP_PAGE
        for page_number in (1, deep):
            step += 1
            if len(found) >= wanted:
                return finish()
            try:
                if not open_search(session, query, page_number):
                    people = has_people(session)
                    if page_number == deep:
                        move_on(query, deep, people)
                    if people:
                        without_invite += 1
                        print(f"[{step}/{total_steps}] results without an Invite link: {query} p{page_number}",
                              file=sys.stderr, flush=True)
                        continue
                    print(f"[{step}/{total_steps}] no results: {query} p{page_number}", file=sys.stderr, flush=True)
                    if recorder is not None:
                        recorder.capture(session, "search-no-results")
                    continue
                if page_number == deep:
                    move_on(query, deep, True)
                shown = cards(session)
                if not shown:
                    without_invite += 1
                for card in shown:
                    candidate = candidate_from_card(card, companies, terms)
                    if candidate is None:
                        continue
                    found.setdefault(candidate["profile_url"], candidate)
                failures = 0
                print(f"[{step}/{total_steps}] {query} p{page_number} -> {len(found)} candidates",
                      file=sys.stderr, flush=True)
            except (cdp.BrowserError, OSError) as error:
                failures += 1
                print(f"[{step}/{total_steps}] browser problem: {error}", file=sys.stderr, flush=True)
                if failures >= 2:
                    if not found:
                        raise
                    return finish()
                continue
            if pause:
                time.sleep(random.uniform(*QUERY_PAUSE_SECONDS))
    return finish()


def invite(session: cdp.Session, slug: str, note: str = "") -> str:
    if not open_invite_dialog(session, slug):
        if session_blocked(session):
            return "blocked"
        if session.deep_contains(page.INVITE_LIMIT_TEXT):
            return "limit_reached"
        return "no_dialog"

    if note and session.dom_click_text(page.ADD_NOTE_LABEL):
        time.sleep(2.0)
        area = session.find_node_by_name("textarea")
        if area is not None:
            session.set_value(area, note)
            time.sleep(random.uniform(1.0, 2.0))
            if not session.dom_click_text(page.SEND_LABEL):
                return "no_send_button"
        elif not session.dom_click_text(page.SEND_WITHOUT_NOTE_LABEL):
            return "no_send_button"
    elif not session.dom_click_text(page.SEND_WITHOUT_NOTE_LABEL) and not session.dom_click_text(page.SEND_LABEL):
        return "no_send_button"

    for _ in range(12):
        time.sleep(1.5)
        if not session.deep_contains(page.INVITE_DIALOG_TEXT):
            break
    # A closed dialog alone proves nothing: the limit window or a sign-in page also replace it.
    if session_blocked(session):
        return "blocked"
    if session.deep_contains(page.INVITE_LIMIT_TEXT):
        return "limit_reached"
    if session.deep_contains(page.INVITE_DIALOG_TEXT):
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

    def held_back() -> tuple[dict | None, int | None]:
        """(answer, week_left): an answer stops the run; week_left is what the weekly cap still allows.

        Dry runs never send, so they get neither an answer nor a weekly budget.
        """
        if dry_run:
            return None, None
        if not force and not store.is_due(current_day):
            return {"status": "not_due", "sent": 0, "last_run": str(store.last_run())}, None
        week_sent = store.sent_since(week_start(now or datetime.now().astimezone()))
        remaining = weekly_limit - week_sent
        if remaining <= 0:
            # Not a run: the next scheduled one tries again once a new week starts on Monday.
            return {"status": "weekly_limit", "sent": 0, "week_sent": week_sent, "weekly_limit": weekly_limit}, None
        return None, remaining

    answer, week_left = held_back()
    if answer:
        return answer
    # Manual runs (--force, --dry-run) wait for the scheduled jobs exactly like the units do.
    with browser_lock():
        # Ask again under the lock: a run that waited here may find that the one before it sent today.
        answer, week_left = held_back()
        if answer:
            return answer
        if week_left is not None:
            limit = min(limit, week_left)
        session = cdp.attach()
        diagnostics_dir = store.path.parent / "diagnostics"
        # Separate quotas: empty search pages must not use up the captures of failed invitations.
        recorder = Recorder("invite", diagnostics_dir)
        search_recorder = Recorder("search", diagnostics_dir, per_run=SEARCH_CAPTURES)
        try:
            session.call("Page.enable")
            session.call("Runtime.enable")
            # Cards and dialogs are text: no images, video or fonts for this session.
            session.call("Network.enable")
            session.call("Network.setBlockedURLs", {"urls": list(page.INVITE_BLOCKED_URLS)})
            attempted = store.attempted()
            try:
                found = collect(session, search_queries(profile_text), limit * 4, pause=not dry_run,
                                recorder=search_recorder, store=store, advance=not dry_run)
            except SessionBlocked as error:
                print(f"session blocked: {error}", file=sys.stderr, flush=True)
                return {"status": "blocked", "sent": 0, "results": []}
            if not found:
                return {"status": "no_candidates", "sent": 0, "results": []}
            candidates = [person for person in found if person["profile_url"] not in attempted]
            ordered = rank(candidates)
            results = []
            # Templates of notes sent lately, oldest first: each new note picks one nobody got recently.
            used_notes: dict[str, None] = {}
            for name, note in store.recent_notes(NOTE_REPEAT_DAYS, now):
                remember_note(used_notes, note_template_of(note, name))
            sent = 0
            # Sent and unconfirmed attempts of this run, against what the weekly cap leaves.
            counted = 0
            for person in ordered:
                if sent >= limit or (week_left is not None and counted >= week_left):
                    break
                if dry_run:
                    preview_note = build_note(person, note_template, avoid=used_notes) if wants_note(person) else ""
                    if preview_note:
                        remember_note(used_notes, note_template_of(preview_note, person["name"]))
                    results.append({
                        "name": person["name"], "tier": person["tier"], "stack": person["stack"],
                        "headline": person["headline"], "location": person["location"],
                        "hiring": person["hiring"], "outcome": "candidate",
                        "note": preview_note,
                    })
                    sent += 1
                    continue
                note = build_note(person, note_template, avoid=used_notes) if wants_note(person) else ""
                if note:
                    remember_note(used_notes, note_template_of(note, person["name"]))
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
                if outcome in DIAGNOSED_OUTCOMES:
                    recorder.capture(session, outcome)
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
