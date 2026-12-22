"""SQLite log of every vacancy looked at, and of the companies an application went to."""

import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS vacancies (
    url TEXT PRIMARY KEY,
    site TEXT NOT NULL,
    company TEXT NOT NULL DEFAULT '',
    company_key TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    letter TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    location TEXT NOT NULL DEFAULT '',
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS vacancies_company_idx ON vacancies(company_key, status, updated_ts);
CREATE INDEX IF NOT EXISTS vacancies_site_idx ON vacancies(site, status, updated_ts);
"""

# The application reached the company: these count toward the day.
# "unconfirmed" was sent but the page did not show the sent state; it is never sent again.
SENT = ("sent", "unconfirmed")
# The role has an application, sent by a job or by the owner.
APPLIED = (*SENT, "already", "needs_owner")
# Sent, but the site waits for a code or a link from the owner's e-mail, or for a human check.
NEEDS_OWNER = "needs_owner"
# Judged a fit and given a letter, but not sent yet.
READY = "ready"
# A DOU vacancy whose application goes through the company's own site: "external" until judged, then
# READY_EXTERNAL with its letter (the reason keeps the site's apply link).
EXTERNAL = "external"
READY_EXTERNAL = "ready_external"
# Every other status ("already", "no_form", "unfit", "excluded", "failed") only marks the vacancy as
# seen; "cooldown" remains on vacancies skipped while a company waited 60 days after an application.

# A judged vacancy's place in the owner's priority list (1 = most wanted); 0 when it matches no entry or
# the owner gave none. Ranked vacancies go first, by rank, then the one judged first.
QUEUE_ORDER_SQL = "priority = 0, priority, updated_ts"


def queue_order(row: dict) -> tuple:
    """The same order as QUEUE_ORDER_SQL, for rows of two queues sorted together."""
    return (row["priority"] == 0, row["priority"], row["updated_ts"])


def role_key(company: str, title: str) -> str:
    """The same role under another address: the company and the title, letters and digits only."""
    return "|".join(re.sub(r"[^\w#+]|_", "", part.casefold()) for part in (company, title))


def company_key(name: str) -> str:
    return " ".join(name.casefold().split())


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as database, database:
            database.executescript(SCHEMA)
            # A log from before the priority list or before the company applications gets the new columns.
            for name, kind in (("priority", "INTEGER NOT NULL DEFAULT 0"), ("location", "TEXT NOT NULL DEFAULT ''")):
                if name in {row["name"] for row in database.execute("PRAGMA table_info(vacancies)")}:
                    continue
                try:
                    database.execute(f"ALTER TABLE vacancies ADD COLUMN {name} {kind}")
                except sqlite3.OperationalError:
                    # Another process opening the log at the same moment may have added it first.
                    if name not in {row["name"] for row in database.execute("PRAGMA table_info(vacancies)")}:
                        raise
        # The data folder is traversable for the browser user, who reads the resume there.
        os.chmod(self.path, 0o600)

    def connect(self) -> sqlite3.Connection:
        database = sqlite3.connect(self.path, timeout=30)
        database.row_factory = sqlite3.Row
        return database

    def known(self, url: str) -> bool:
        with closing(self.connect()) as database:
            return database.execute("SELECT 1 FROM vacancies WHERE url = ?", (url,)).fetchone() is not None

    def record(self, url: str, site: str, company: str, title: str, status: str,
               reason: str = "", letter: str = "", ts: float | None = None, priority: int = 0,
               location: str = "", only_new: bool = False) -> None:
        """Log a vacancy, or its new status; with only_new a vacancy another run logged meanwhile stays as it is."""
        stamp = time.time() if ts is None else ts
        update = "NOTHING" if only_new else """UPDATE SET status = excluded.status, reason = excluded.reason,
                       letter = CASE WHEN excluded.letter != '' THEN excluded.letter ELSE vacancies.letter END,
                       priority = excluded.priority, updated_ts = excluded.updated_ts"""
        with closing(self.connect()) as database, database:
            database.execute(
                f"""INSERT INTO vacancies (url, site, company, company_key, title, status, reason, letter,
                                          priority, location, created_ts, updated_ts)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(url) DO {update}""",
                (url, site, company, company_key(company), title, status, reason, letter, priority,
                 location, stamp, stamp))

    def status(self, url: str) -> str:
        with closing(self.connect()) as database:
            row = database.execute("SELECT status FROM vacancies WHERE url = ?", (url,)).fetchone()
        return row["status"] if row else ""

    def move(self, url: str, expected: str, status: str, reason: str = "") -> bool:
        """Change the status only from the expected one; False when another run changed it first."""
        with closing(self.connect()) as database, database:
            changed = database.execute(
                "UPDATE vacancies SET status = ?, reason = ?, updated_ts = ? WHERE url = ? AND status = ?",
                (status, reason, time.time(), url, expected)).rowcount
        return changed == 1

    def sent_since(self, site: str, since: float) -> int:
        marks = ",".join("?" * len(SENT))
        with closing(self.connect()) as database:
            return database.execute(
                f"SELECT COUNT(*) FROM vacancies WHERE site = ? AND status IN ({marks}) AND updated_ts >= ?",
                (site, *SENT, since)).fetchone()[0]

    def ready(self, site: str, status: str = READY) -> list[dict]:
        """The judged vacancies waiting to be sent, in the order they go out."""
        with closing(self.connect()) as database:
            rows = database.execute(
                f"SELECT * FROM vacancies WHERE site = ? AND status = ? ORDER BY {QUEUE_ORDER_SQL}",
                (site, status)).fetchall()
        return [dict(row) for row in rows]

    def rows(self, site: str, status: str, limit: int = 1000) -> list[dict]:
        with closing(self.connect()) as database:
            rows = database.execute(
                "SELECT * FROM vacancies WHERE site = ? AND status = ? ORDER BY updated_ts LIMIT ?",
                (site, status, limit)).fetchall()
        return [dict(row) for row in rows]

    def with_status(self, statuses: tuple) -> list[dict]:
        """The site, company, title and last change of every vacancy in one of these statuses."""
        marks = ",".join("?" * len(statuses))
        with closing(self.connect()) as database:
            rows = database.execute(f"SELECT site, company, title, updated_ts FROM vacancies WHERE status IN ({marks})", statuses).fetchall()
        return [dict(row) for row in rows]

    def latest(self, limit: int = 30, status: str | None = None) -> list[dict]:
        query, params = "SELECT * FROM vacancies", []
        if status:
            query, params = query + " WHERE status = ?", [status]
        with closing(self.connect()) as database:
            rows = database.execute(query + " ORDER BY updated_ts DESC LIMIT ?", (*params, limit)).fetchall()
        return [dict(row) for row in rows]
