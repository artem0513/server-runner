"""SQLite record of invitation attempts and of the last invite run."""

import sqlite3
import time
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

RUN_INTERVAL = timedelta(days=2)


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
                      time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                      person.get("headline", ""), person.get("location", ""), person.get("tier", 0), note))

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
