"""Drive the logged-in LinkedIn session in the server browser: find recruiters and send invitations."""

import json
import random
import sqlite3
import time
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

import scout_browser

SEARCH_URL = (
    "https://www.linkedin.com/search/results/people/?keywords={keywords}"
    "&network=%5B%22S%22%2C%22O%22%5D"
)
STACK_TERMS = (".NET", "C#", "ASP.NET", "Angular", "React", "TypeScript", "Azure", "Python", "AI")
GEO_TERMS = (
    "Ukraine", "Kyiv", "Lviv", "remote Europe", "Poland remote", "Romania remote",
    "Germany remote", "Netherlands remote", "United States remote", "worldwide remote",
    "European Union remote", "Czech remote", "Spain remote", "Portugal remote",
)
RUN_INTERVAL = timedelta(days=2)
PAUSE_BUCKETS = ((0.7, 60, 160), (0.2, 160, 320), (0.1, 320, 600))
QUERY_PAUSE_SECONDS = (20, 70)
NOTE_LIMIT = 300
DEFAULT_NOTE = (
    "Hi {name}, I am a Senior/Lead .NET engineer (C#, Angular, Azure) looking for fully remote roles. "
    "Your .NET openings look like a fit, so I would be glad to connect."
)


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


class InviteStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as database:
            database.execute("""
                CREATE TABLE IF NOT EXISTS invites (
                    profile_url TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    attempted_at TEXT NOT NULL
                )
                """)
            database.execute("""
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    ran_on TEXT NOT NULL
                )
                """)

    def connect(self) -> sqlite3.Connection:
        database = sqlite3.connect(self.path)
        database.row_factory = sqlite3.Row
        return database

    def attempted(self) -> set[str]:
        with closing(self.connect()) as database:
            return {row[0] for row in database.execute("SELECT profile_url FROM invites")}

    def record(self, profile_url: str, name: str, outcome: str) -> None:
        with closing(self.connect()) as database, database:
            database.execute("""
                INSERT INTO invites (profile_url, name, outcome, attempted_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(profile_url) DO UPDATE SET outcome = excluded.outcome,
                    attempted_at = excluded.attempted_at
                """, (profile_url, name, outcome, time.strftime("%Y-%m-%dT%H:%M:%S%z")))

    def sent_today(self) -> int:
        with closing(self.connect()) as database:
            row = database.execute(
                "SELECT COUNT(*) FROM invites WHERE outcome = 'sent' AND attempted_at LIKE ?",
                (time.strftime("%Y-%m-%d") + "%",),
            ).fetchone()
            return int(row[0])

    def last_run(self) -> date | None:
        with closing(self.connect()) as database:
            row = database.execute("SELECT ran_on FROM runs WHERE id = 1").fetchone()
        return date.fromisoformat(row[0]) if row else None

    def is_due(self, today: date, interval: timedelta = RUN_INTERVAL) -> bool:
        previous = self.last_run()
        return previous is None or today - previous >= interval

    def mark_run(self, today: date) -> None:
        with closing(self.connect()) as database, database:
            database.execute(
                "INSERT INTO runs (id, ran_on) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET ran_on = excluded.ran_on",
                (today.isoformat(),),
            )


def search_queries(profile: str, limit: int = 8) -> list[str]:
    lowered = profile.casefold()
    stacks = [term for term in STACK_TERMS if term.casefold() in lowered] or [".NET"]
    queries = []
    for index, geo in enumerate(GEO_TERMS):
        stack = stacks[index % len(stacks)]
        prefix = "IT recruiter" if index % 2 == 0 else "technical recruiter"
        queries.append(f"{prefix} {stack} {geo}")
        if len(queries) >= limit:
            break
    return queries


def cards(session: scout_browser.Session) -> list[dict]:
    return session.evaluate("""
        (() => {
          const out = [];
          for (const invite of document.querySelectorAll('a[aria-label^="Invite "]')) {
            const label = invite.getAttribute('aria-label') || '';
            const name = label.replace(/^Invite\\s+/, '').replace(/\\s+to connect$/, '');
            const href = invite.getAttribute('href') || '';
            const match = href.match(/vanityName=([^&]+)/);
            if (!name || !match) continue;
            out.push({slug: decodeURIComponent(match[1]), name: name});
          }
          return out;
        })()
    """) or []


def invite_visible(session: scout_browser.Session, slug: str) -> bool:
    return bool(session.evaluate("""
        Array.from(document.querySelectorAll('a[aria-label^="Invite "]'))
          .some(el => (el.getAttribute('href') || '').includes(encodeURIComponent(%s)))
    """ % json.dumps(slug)))


def open_search(session: scout_browser.Session, query: str) -> bool:
    session.navigate(SEARCH_URL.format(keywords=quote(query)))
    if not session.wait_for("document.querySelectorAll('a[aria-label^=\"Invite \"]').length > 0", timeout=30):
        return False
    for _ in range(3):
        session.evaluate("window.scrollBy(0, 1600)")
        time.sleep(random.uniform(1.2, 2.2))
    return True


def invite(session: scout_browser.Session, slug: str, note: str = "") -> str:
    if not invite_visible(session, slug):
        return "not_visible"
    clicked = session.click("""
        Array.from(document.querySelectorAll('a[aria-label^="Invite "]'))
          .find(el => (el.getAttribute('href') || '').includes(encodeURIComponent(%s)))
    """ % json.dumps(slug))
    if not clicked:
        return "not_visible"
    opened = False
    for _ in range(10):
        time.sleep(1.5)
        if session.deep_contains("Add a note to your invitation"):
            opened = True
            break
    if not opened:
        if session.deep_contains("invitation limit"):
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
        if not session.deep_contains("Add a note to your invitation"):
            break
    if session.deep_contains("Add a note to your invitation"):
        return "unconfirmed"
    if invite_visible(session, slug):
        return "unconfirmed"
    return "sent"


def build_note(person: dict, template: str) -> str:
    name = (person.get("name") or "there").split()[0]
    return template.replace("{name}", name)[:NOTE_LIMIT]


def run(
    store: InviteStore,
    profile_text: str,
    *,
    limit: int,
    dry_run: bool = False,
    pause: bool = True,
    force: bool = False,
    note_template: str = DEFAULT_NOTE,
    today: date | None = None,
) -> dict:
    current_day = today or date.today()
    if not dry_run and not force and not store.is_due(current_day):
        return {"status": "not_due", "sent": 0, "last_run": str(store.last_run())}
    session = scout_browser.attach()
    try:
        session.call("Page.enable")
        session.call("Runtime.enable")
        attempted = store.attempted()
        queries = search_queries(profile_text)
        results = []
        sent = 0
        for query in queries:
            if sent >= limit:
                break
            if not open_search(session, query):
                continue
            for person in cards(session):
                profile_url = "https://www.linkedin.com/in/" + person["slug"]
                if profile_url in attempted:
                    continue
                if dry_run:
                    results.append({"name": person["name"], "url": profile_url, "outcome": "candidate"})
                    sent += 1
                    if sent >= limit:
                        break
                    continue
                outcome = invite(session, person["slug"], build_note(person, note_template))
                store.record(profile_url, person["name"], outcome)
                attempted.add(profile_url)
                results.append({"name": person["name"], "url": profile_url, "outcome": outcome})
                if outcome == "sent":
                    sent += 1
                if outcome == "limit_reached":
                    return {"status": "limit_reached", "sent": sent, "results": results}
                if sent >= limit:
                    break
                if pause and outcome == "sent":
                    time.sleep(next_pause_seconds())
            time.sleep(random.uniform(*QUERY_PAUSE_SECONDS))
        if sent and not dry_run:
            store.mark_run(current_day)
        return {"status": "ok", "sent": sent, "dry_run": dry_run, "results": results}
    finally:
        session.close()
