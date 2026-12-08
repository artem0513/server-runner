"""SQLite record of invitation attempts and of the last invite run."""

import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

RUN_INTERVAL = timedelta(days=2)
# Format of invites.attempted_at; written by record() and read back for the weekly count.
ATTEMPT_FORMAT = "%Y-%m-%dT%H:%M:%S%z"
# Outcomes that LinkedIn may have counted against the weekly invitation limit.
# "unconfirmed" counts too: the dialog stayed open, but the invitation may still have gone out.
WEEKLY_COUNTED = ("sent", "unconfirmed")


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
                    attempted_at TEXT NOT NULL,
                    headline TEXT NOT NULL DEFAULT '',
                    location TEXT NOT NULL DEFAULT '',
                    tier INTEGER NOT NULL DEFAULT 0
                )
                """)
            for column, definition in (
                ("headline", "TEXT NOT NULL DEFAULT ''"),
                ("location", "TEXT NOT NULL DEFAULT ''"),
                ("tier", "INTEGER NOT NULL DEFAULT 0"),
                ("note", "TEXT NOT NULL DEFAULT ''"),
            ):
                try:
                    database.execute(f"ALTER TABLE invites ADD COLUMN {column} {definition}")
                except sqlite3.OperationalError:
                    pass
            database.execute("""
                CREATE TABLE IF NOT EXISTS query_pages (
                    query TEXT PRIMARY KEY,
                    page INTEGER NOT NULL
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
        # Only a delivered invitation makes a person ineligible. Anything that
        # failed (no dialog, limit, browser error) must be retried next run,
        # otherwise a single bad run quietly burns the whole shortlist.
        blocking = ("sent", "unconfirmed", "withdrawn")
        marks = ", ".join("?" * len(blocking))
        with closing(self.connect()) as database:
            return {row[0] for row in database.execute(
                f"SELECT profile_url FROM invites WHERE outcome IN ({marks})", blocking)}

    def record(self, person: dict, outcome: str, note: str = "") -> None:
        with closing(self.connect()) as database, database:
            database.execute("""
                INSERT INTO invites (profile_url, name, outcome, attempted_at, headline, location, tier, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_url) DO UPDATE SET outcome = excluded.outcome,
                    attempted_at = excluded.attempted_at, headline = excluded.headline,
                    location = excluded.location, tier = excluded.tier, note = excluded.note
                """, (person["profile_url"], person["name"], outcome,
                      time.strftime(ATTEMPT_FORMAT),
                      person.get("headline", ""), person.get("location", ""), person.get("tier", 0), note))

    def sent_today(self) -> int:
        with closing(self.connect()) as database:
            row = database.execute(
                "SELECT COUNT(*) FROM invites WHERE outcome = 'sent' AND attempted_at LIKE ?",
                (time.strftime("%Y-%m-%d") + "%",),
            ).fetchone()
            return int(row[0])

    def recent_notes(self, days: int, now: datetime | None = None) -> list[tuple[str, str]]:
        """(name, note) of sent invitations with a note from the last `days` days, oldest first."""
        since = ((now or datetime.now().astimezone()) - timedelta(days=days)).date().isoformat()
        marks = ", ".join("?" * len(WEEKLY_COUNTED))
        with closing(self.connect()) as database:
            return [(row[0], row[1]) for row in database.execute(
                f"SELECT name, note FROM invites WHERE note <> '' AND outcome IN ({marks}) "
                "AND attempted_at >= ? ORDER BY attempted_at", (*WEEKLY_COUNTED, since))]

    def sent_since(self, since: datetime) -> int:
        """Invitations counted against LinkedIn's limit that were attempted at or after `since` (aware)."""
        marks = ", ".join("?" * len(WEEKLY_COUNTED))
        with closing(self.connect()) as database:
            stamps = [row[0] for row in database.execute(
                f"SELECT attempted_at FROM invites WHERE outcome IN ({marks})", WEEKLY_COUNTED)]
        count = 0
        for stamp in stamps:
            try:
                attempted = datetime.strptime(stamp, ATTEMPT_FORMAT)
            except ValueError:
                # An unreadable stamp is counted: the cap must err towards sending fewer invitations.
                count += 1
                continue
            if attempted >= since:
                count += 1
        return count

    def deep_page(self, query: str, default: int) -> int:
        """The deeper results page to read next for this query."""
        with closing(self.connect()) as database:
            row = database.execute("SELECT page FROM query_pages WHERE query = ?", (query,)).fetchone()
        return int(row[0]) if row else default

    def set_deep_page(self, query: str, page: int) -> None:
        with closing(self.connect()) as database, database:
            database.execute(
                "INSERT INTO query_pages (query, page) VALUES (?, ?) "
                "ON CONFLICT(query) DO UPDATE SET page = excluded.page", (query, page))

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
