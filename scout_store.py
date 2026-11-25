import re
import sqlite3
from contextlib import closing
from dataclasses import astuple, dataclass, fields
from datetime import date, timedelta
from pathlib import Path
from unicodedata import normalize
from urllib.parse import quote, unquote, urlsplit


BATCH_LIMIT = 30
BATCH_INTERVAL = timedelta(days=2)
LINKEDIN_PROFILE_PATH = "/in/"
LOCAL_EVIDENCE_SUFFIXES = (".localhost", ".local", ".internal", ".test", ".invalid")


@dataclass(frozen=True)
class Candidate:
    profile_url: str
    name: str
    company: str
    role: str
    location: str
    evidence_url: str
    match_reason: str


CANDIDATE_FIELDS = tuple(field.name for field in fields(Candidate))


def name_words(value: str) -> frozenset[str]:
    return frozenset(re.findall(r"[^\W_]+", normalize("NFKC", value).casefold()))


def canonical_profile(url: str) -> str:
    parts = urlsplit(url.strip())
    hostname = parts.hostname or ""
    slug = unquote(parts.path.removesuffix("/").removeprefix(LINKEDIN_PROFILE_PATH))
    if (
        parts.scheme != "https"
        or parts.netloc.lower() != hostname
        or not re.fullmatch(r"(?:(?:www|[a-z]{2})\.)?linkedin\.com", hostname)
        or not parts.path.startswith(LINKEDIN_PROFILE_PATH)
        or not re.fullmatch(r"[\w-]+", slug)
    ):
        raise ValueError("Expected a public HTTPS LinkedIn profile URL")
    return f"https://www.linkedin.com{LINKEDIN_PROFILE_PATH}{quote(slug.lower())}"


def is_public_https_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        hostname = (parts.hostname or "").rstrip(".")
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.username is None
        and re.fullmatch(r"(?:[\w-]+\.)+[a-z][\w-]*", hostname) is not None
        and not hostname.endswith(LOCAL_EVIDENCE_SUFFIXES)
    )


def parse_candidates(document: object) -> list[Candidate]:
    if not isinstance(document, dict) or not isinstance(document.get("candidates"), list):
        raise ValueError("Expected an object with a candidates array")
    candidates = []
    for index, item in enumerate(document["candidates"], start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Candidate {index} must be an object")
        record = {}
        for field in CANDIDATE_FIELDS:
            value = item.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Candidate {index} requires {field}")
            record[field] = value.strip()
        record["profile_url"] = canonical_profile(record["profile_url"])
        if not is_public_https_url(record["evidence_url"]):
            raise ValueError(f"Candidate {index} requires a public HTTPS evidence_url")
        candidates.append(Candidate(**record))
    return candidates


class ScoutStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as database:
            database.execute("""
                CREATE TABLE IF NOT EXISTS candidates (
                    profile_url TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    company TEXT NOT NULL,
                    role TEXT NOT NULL,
                    location TEXT NOT NULL,
                    evidence_url TEXT NOT NULL,
                    match_reason TEXT NOT NULL,
                    batch_date TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'prepared'
                        CHECK (status IN ('prepared', 'simulated'))
                )
                """)

    def connect(self) -> sqlite3.Connection:
        database = sqlite3.connect(self.path)
        database.row_factory = sqlite3.Row
        return database

    @staticmethod
    def due(database: sqlite3.Connection, today: date) -> bool:
        previous = database.execute("SELECT MAX(batch_date) FROM candidates").fetchone()[0]
        return previous is None or today - date.fromisoformat(previous) >= BATCH_INTERVAL

    def is_due(self, today: date) -> bool:
        with closing(self.connect()) as database:
            return self.due(database, today)

    def add_batch(self, candidates: list[Candidate], today: date) -> list[Candidate]:
        added = []
        with closing(self.connect()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            if not self.due(database, today):
                return added
            for person in candidates:
                cursor = database.execute("""
                    INSERT INTO candidates (profile_url, name, company, role, location,
                                            evidence_url, match_reason, batch_date)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(profile_url) DO NOTHING
                    """, (*astuple(person), today.isoformat()))
                if cursor.rowcount:
                    added.append(person)
                    if len(added) == BATCH_LIMIT:
                        break
        return added

    def records(self) -> list[dict]:
        with closing(self.connect()) as database:
            rows = database.execute("SELECT * FROM candidates ORDER BY batch_date DESC, rowid")
            return [dict(row) for row in rows]

    def simulate_invite(self, url: str) -> bool:
        with closing(self.connect()) as database, database:
            cursor = database.execute("""
                UPDATE candidates SET status = 'simulated'
                WHERE profile_url = ? AND status = 'prepared'
                """, (canonical_profile(url),))
            return cursor.rowcount == 1
