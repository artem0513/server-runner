"""SQLite storage for published posts, their metrics and the learned insights."""

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    topic TEXT NOT NULL,
    format TEXT NOT NULL,
    text TEXT NOT NULL,
    image_path TEXT,
    image_title TEXT,
    image_page TEXT,
    image_credit TEXT,
    image_license TEXT,
    image_kind TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',
    linkedin_url TEXT,
    published_at TEXT
);
CREATE TABLE IF NOT EXISTS metrics (
    post_id INTEGER NOT NULL,
    measured_at TEXT NOT NULL,
    reactions INTEGER NOT NULL DEFAULT 0,
    comments INTEGER NOT NULL DEFAULT 0,
    reposts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (post_id, measured_at)
);
CREATE TABLE IF NOT EXISTS insights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    note TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS topic_failures (
    topic TEXT PRIMARY KEY,
    tried_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS posts_status_idx ON posts(status, published_at);
CREATE TABLE IF NOT EXISTS inspirations (
    key TEXT PRIMARY KEY,
    link TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    reactions INTEGER NOT NULL DEFAULT 0,
    comments INTEGER NOT NULL DEFAULT 0,
    reposts INTEGER NOT NULL DEFAULT 0,
    media TEXT NOT NULL DEFAULT 'text',
    source TEXT NOT NULL DEFAULT '',
    collected_ts REAL NOT NULL,
    media_path TEXT NOT NULL DEFAULT '',
    content_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',
    reason TEXT NOT NULL DEFAULT '',
    analysis TEXT NOT NULL DEFAULT '{}',
    used_ts REAL
);
CREATE TABLE IF NOT EXISTS engagements (
    target TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as database, database:
            database.executescript(SCHEMA)
            # A database made before these columns existed gets them here (CREATE TABLE does not add them).
            for table, column in (("inspirations", "media_path"), ("inspirations", "content_key"), ("posts", "image_kind")):
                if column not in {row["name"] for row in database.execute(f"PRAGMA table_info({table})")}:
                    try:
                        database.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
                    except sqlite3.OperationalError:
                        # Another job starting at the same moment added it first.
                        if column not in {row["name"] for row in database.execute(f"PRAGMA table_info({table})")}:
                            raise

    def connect(self) -> sqlite3.Connection:
        database = sqlite3.connect(self.path, timeout=30)
        database.row_factory = sqlite3.Row
        return database

    # --- posts ---------------------------------------------------------

    def save_draft(self, post: dict) -> int:
        with closing(self.connect()) as database, database:
            cursor = database.execute(
                """INSERT INTO posts (created_at, topic, format, text, image_path, image_title,
                                      image_page, image_credit, image_license, image_kind, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft')""",
                (now(), post["topic"], post["format"], post["text"], post.get("image_path"),
                 post.get("image_title"), post.get("image_page"), post.get("image_credit"),
                 post.get("image_license"), post.get("image_kind", "")),
            )
            return int(cursor.lastrowid)

    def mark_published(self, post_id: int, url: str) -> None:
        with closing(self.connect()) as database, database:
            database.execute(
                "UPDATE posts SET status = 'published', linkedin_url = ?, published_at = ? WHERE id = ?",
                (url, now(), post_id),
            )

    def set_url(self, post_id: int, url: str) -> None:
        with closing(self.connect()) as database, database:
            database.execute("UPDATE posts SET linkedin_url = ? WHERE id = ?", (url, post_id))

    def published_without_url(self, max_age_days: int = 21) -> list[dict]:
        return [post for post in self.posts_to_measure(max_age_days) if not post.get("linkedin_url")]

    def mark_unconfirmed(self, post_id: int) -> None:
        """Post was pressed but not confirmed: the next run looks it up before writing a new one."""
        with closing(self.connect()) as database, database:
            database.execute("UPDATE posts SET status = 'unconfirmed' WHERE id = ?", (post_id,))

    def unconfirmed(self) -> list[dict]:
        with closing(self.connect()) as database:
            rows = database.execute("SELECT * FROM posts WHERE status = 'unconfirmed' ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def known_urls(self) -> set[str]:
        with closing(self.connect()) as database:
            return {row[0] for row in database.execute(
                "SELECT linkedin_url FROM posts WHERE linkedin_url IS NOT NULL AND linkedin_url != ''")}

    def published_on(self, day: str) -> bool:
        """A post went out on this local date (YYYY-MM-DD)."""
        with closing(self.connect()) as database:
            return database.execute(
                "SELECT 1 FROM posts WHERE status = 'published' AND published_at LIKE ?", (day + "%",)
            ).fetchone() is not None

    def mark_failed(self, post_id: int) -> None:
        with closing(self.connect()) as database, database:
            database.execute("UPDATE posts SET status = 'failed' WHERE id = ?", (post_id,))

    def recent(self, limit: int = 10) -> list[dict]:
        with closing(self.connect()) as database:
            rows = database.execute(
                "SELECT * FROM posts ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def published(self, limit: int = 30) -> list[dict]:
        with closing(self.connect()) as database:
            rows = database.execute(
                "SELECT * FROM posts WHERE status = 'published' ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def posts_to_measure(self, max_age_days: int = 21) -> list[dict]:
        with closing(self.connect()) as database:
            rows = database.execute(
                """SELECT * FROM posts
                   WHERE status = 'published'
                     AND published_at > datetime('now', ?)
                   ORDER BY id DESC""",
                (f"-{max_age_days} days",),
            ).fetchall()
        return [dict(row) for row in rows]

    # --- metrics -------------------------------------------------------

    def add_metrics(self, post_id: int, reactions: int, comments: int, reposts: int) -> None:
        with closing(self.connect()) as database, database:
            database.execute(
                "INSERT OR REPLACE INTO metrics (post_id, measured_at, reactions, comments, reposts) VALUES (?, ?, ?, ?, ?)",
                (post_id, now(), reactions, comments, reposts),
            )

    def latest_metrics(self, post_id: int) -> dict:
        with closing(self.connect()) as database:
            row = database.execute(
                "SELECT * FROM metrics WHERE post_id = ? ORDER BY measured_at DESC LIMIT 1", (post_id,)
            ).fetchone()
        return dict(row) if row else {"reactions": 0, "comments": 0, "reposts": 0}

    def ranked(self, limit: int = 10) -> list[dict]:
        """Published posts with their latest metrics, best engagement first.

        The "adapted" ones are left out: until 2026-12-22 they were reworked jokes and memes, and the
        writer and the learned pattern must not take them as an example.
        """
        scored = []
        for post in self.published(limit=200):
            if post["format"] == "adapted":
                continue
            metric = self.latest_metrics(post["id"])
            post["metrics"] = metric
            post["score"] = engagement(metric)
            scored.append(post)
        scored.sort(key=lambda item: (item["score"], item["id"]), reverse=True)
        return scored[:limit]

    # --- insights ------------------------------------------------------

    def set_insight(self, note: str) -> None:
        with closing(self.connect()) as database, database:
            database.execute("INSERT INTO insights (created_at, note) VALUES (?, ?)", (now(), note))

    def latest_insight(self) -> str:
        with closing(self.connect()) as database:
            row = database.execute("SELECT note FROM insights ORDER BY id DESC LIMIT 1").fetchone()
        return row["note"] if row else ""

    def stats(self) -> dict:
        with closing(self.connect()) as database:
            total = database.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
            published = database.execute("SELECT COUNT(*) FROM posts WHERE status='published'").fetchone()[0]
        return {"total": total, "published": published}

    # --- topics that could not be paired with a real image --------------

    def record_topic_failure(self, topic: str) -> None:
        with closing(self.connect()) as database, database:
            database.execute(
                "INSERT INTO topic_failures (topic, tried_at) VALUES (?, ?) "
                "ON CONFLICT(topic) DO UPDATE SET tried_at = excluded.tried_at",
                (topic, now()),
            )

    def recent_topic_failures(self, days: int = 14) -> set[str]:
        with closing(self.connect()) as database:
            rows = database.execute(
                "SELECT topic FROM topic_failures WHERE tried_at > datetime('now', ?)", (f"-{days} days",)
            ).fetchall()
        return {row["topic"].casefold() for row in rows}


    # --- popular posts collected for reworking as own posts -------------

    def inspiration_keys(self) -> set[str]:
        with closing(self.connect()) as database:
            return {row[0] for row in database.execute("SELECT key FROM inspirations")}

    def add_inspirations(self, items: list[dict]) -> int:
        """Store newly found posts; a key seen before is left as it is. Returns how many were new."""
        added = 0
        with closing(self.connect()) as database, database:
            for item in items:
                cursor = database.execute(
                    """INSERT OR IGNORE INTO inspirations
                       (key, link, author, text, reactions, comments, reposts, media, source, collected_ts,
                        media_path)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (item["key"], item["link"], item.get("author", ""), item.get("text", ""),
                     int(item.get("reactions", 0)), int(item.get("comments", 0)), int(item.get("reposts", 0)),
                     item.get("media", "text"), item.get("source", ""), time.time(), item.get("media_path", "")))
                added += cursor.rowcount
        return added

    def inspirations(self, status: str, max_age_days: float | None = None, limit: int = 50) -> list[dict]:
        """Collected posts in this status, most engaging first."""
        since = time.time() - max_age_days * 86400 if max_age_days is not None else 0
        with closing(self.connect()) as database:
            rows = database.execute(
                """SELECT * FROM inspirations WHERE status = ? AND collected_ts >= ?
                   ORDER BY reactions + 3 * comments + 2 * reposts DESC, collected_ts DESC LIMIT ?""",
                (status, since, limit)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["analysis"] = json.loads(item.get("analysis") or "{}")
            except ValueError:
                item["analysis"] = {}
            result.append(item)
        return result

    def update_analysis(self, key: str, analysis: dict) -> None:
        with closing(self.connect()) as database, database:
            database.execute("UPDATE inspirations SET analysis = ? WHERE key = ?", (dumps(analysis), key))

    def judge_inspiration(self, key: str, allowed: bool, reason: str, analysis: dict, content_key: str = "") -> None:
        """Record the verdict; a post whose own text was collected before (feed and search, another day)
        is blocked as a duplicate, so one post is never used twice. A blocked copy does not count: a post
        judged again (under newer rules) is not blocked by its own copy that was blocked as a duplicate."""
        with closing(self.connect()) as database, database:
            if allowed and content_key and database.execute(
                    "SELECT 1 FROM inspirations WHERE content_key = ? AND key <> ? AND status <> 'blocked'",
                    (content_key, key)).fetchone():
                allowed, reason = False, "duplicate of a post collected before"
            database.execute(
                "UPDATE inspirations SET status = ?, reason = ?, analysis = ?, content_key = ? WHERE key = ?",
                ("allowed" if allowed else "blocked", reason[:300], dumps(analysis), content_key, key))

    def mark_inspiration(self, key: str, status: str, reason: str = "") -> None:
        """used: a post was published from it; failed: no acceptable post came out of it."""
        with closing(self.connect()) as database, database:
            database.execute("UPDATE inspirations SET status = ?, reason = ?, used_ts = ? WHERE key = ?",
                             (status, reason[:300], time.time(), key))


class EngagementLog:
    """Replies, comments, likes and skips the engage job made; one row per comment or post."""

    def __init__(self, store: Store):
        self.store = store

    def seen(self, target: str) -> bool:
        with closing(self.store.connect()) as database:
            return database.execute("SELECT 1 FROM engagements WHERE target = ?", (target,)).fetchone() is not None

    def record(self, target: str, kind: str, author: str = "", text: str = "") -> None:
        with closing(self.store.connect()) as database, database:
            database.execute(
                "INSERT OR REPLACE INTO engagements (target, kind, author, text, created_at) VALUES (?, ?, ?, ?, ?)",
                (target, kind, author, text, now()),
            )

    def count_today(self, kind: str, today: str | None = None) -> int:
        day = today or time.strftime("%Y-%m-%d")
        with closing(self.store.connect()) as database:
            row = database.execute("SELECT COUNT(*) FROM engagements WHERE kind = ? AND created_at LIKE ?",
                                   (kind, day + "%")).fetchone()
        return int(row[0])


def engagement(metric: dict) -> int:
    """Comments are worth more than reactions: they cost the reader real effort."""
    return int(metric.get("reactions", 0)) + 3 * int(metric.get("comments", 0)) + 2 * int(metric.get("reposts", 0))


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)
