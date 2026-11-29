"""Drive the logged-in LinkedIn session in the server browser: find recruiters and send invitations."""

import json
import os
import random
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit

from runner.browser import cdp
from runner.browser.lock import browser_lock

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
RUN_INTERVAL = timedelta(days=2)
PAUSE_BUCKETS = ((0.7, 60, 160), (0.2, 160, 320), (0.1, 320, 600))
QUERY_PAUSE_SECONDS = (8, 25)
NOTE_LIMIT = 300
HIRING_WORDS = re.compile(
    r"\bhiring\b|\bwe are hiring\b|\blooking for\b|\brecruiting for\b|\bopen (?:role|position|vacancy)s?\b"
    r"|\bvacanc(?:y|ies)\b|\bнайма\w*|\bшука\w*|\bв поиске\b|\bищем\b|\bпідбір\b",
    re.IGNORECASE,
)
AI_WORDS = re.compile(r"\bai\b|\bllm\b|\brag\b|openai|machine learning|generative", re.IGNORECASE)
AZURE_WORDS = re.compile(r"azure|devops|kubernetes|terraform", re.IGNORECASE)
DOTNET_WORDS = re.compile(r"\.net|c#|csharp|asp\.net|angular|react|full[- ]?stack", re.IGNORECASE)

NOTES = {
    "dotnet": (
        "Hi {name}, I am a Lead Full-Stack engineer in C#/.NET and Angular with Azure experience. "
        "I am looking for a fully remote role and your openings look like a fit, would you be open to connecting?",
        "Hi {name}, I saw you are hiring .NET engineers. I build .NET microservices on Azure with Angular on top "
        "and I am open to fully remote work, so I would be glad to connect.",
        "Hello {name}, I am a Senior/Lead .NET developer with Azure and microservices background looking for "
        "a remote role. Would be great to connect if you are still hiring.",
    ),
    "ai": (
        "Hi {name}, I build RAG and LLM features on Azure OpenAI and Azure AI Search, with .NET and Python "
        "services around them. If you are hiring for AI-adjacent engineering, I would be glad to connect.",
        "Hi {name}, I am a Lead engineer working on RAG pipelines, embeddings and Azure OpenAI in production. "
        "Looking for a fully remote role and your AI hiring caught my eye, may I connect?",
        "Hello {name}, my recent work is LLM integration and vector search over Azure, on top of .NET backends. "
        "If that matches what you are hiring for, I would be happy to connect.",
    ),
    "azure": (
        "Hi {name}, I am a Lead .NET engineer working mostly on Azure: Functions, Service Bus, Kubernetes "
        "and CI/CD. Looking for a fully remote role, would be glad to connect if you are hiring.",
        "Hi {name}, I work with .NET, Azure and Terraform day to day, plus Angular on the front end. "
        "If you are hiring remote engineers, I would like to connect.",
        "Hello {name}, I saw your hiring post. I am a Senior .NET engineer with Azure and DevOps experience "
        "looking for a remote role, happy to connect if it is still relevant.",
    ),
    "generic": (
        "Hi {name}, I am a Lead .NET engineer with Azure, Angular and AI experience looking for a fully remote "
        "role. Would be glad to connect and hear what you are hiring for.",
        "Hi {name}, I am exploring fully remote engineering roles: .NET, Azure, Angular and RAG work. "
        "If you are hiring, I would be happy to connect.",
    ),
}


# Server config of the scout feature; each file can be pointed elsewhere by its own variable.
CONFIG_DIR = Path("/etc/server-runner/scout")

# Empty by default: the real list lives in CONFIG_DIR / "exclusions.txt".
EXCLUDED_COMPANIES: tuple[str, ...] = ()

RECRUITER_WORDS = re.compile(
    r"recruit|talent|sourcer|headhunt|hr manager|people partner|рекрут|підбір|подбор|найм",
    re.IGNORECASE,
)
STACK_TERMS = {
    ".net": 3, "c#": 3, "csharp": 3, "asp.net": 3, "dotnet": 3,
    "azure": 2, "angular": 2, "react": 2, "typescript": 2, "devops": 2,
    "ai": 2, "llm": 2, "rag": 2, "openai": 2, "machine learning": 2, "ml": 1,
    "python": 1, "fastapi": 1, "kubernetes": 1, "terraform": 1, "microservices": 1,
    "full-stack": 1, "full stack": 1, "it": 1, "tech": 1,
}
COUNTRY_ALIASES = {
    "Ukraine": ("ukraine", "ukraina", "україна", "украина", "київ", "киев", "kyiv", "kiev", "lviv", "львів",
                "odesa", "одеса", "kharkiv", "харків", "харьков", "dnipro", "дніпро", "днепр", "zaporizhzhia"),
    "Philippines": ("philippines", "pilipinas", "manila", "cebu", "davao", "quezon"),
    "United States": ("united states", "usa", "u.s.", "california", "new york", "texas", "florida",
                      "illinois", "washington", "boston", "chicago", "austin", "seattle", "atlanta", "denver"),
    "Poland": ("poland", "polska", "warsaw", "krakow", "wroclaw", "poznan", "gdansk"),
    "Romania": ("romania", "bucharest", "cluj", "timisoara", "iasi", "brasov"),
    "Germany": ("germany", "deutschland", "berlin", "munich", "munchen", "hamburg", "frankfurt", "cologne"),
    "Netherlands": ("netherlands", "amsterdam", "rotterdam", "utrecht", "eindhoven", "hague"),
    "Spain": ("spain", "espana", "madrid", "barcelona", "valencia"),
    "Portugal": ("portugal", "lisbon", "lisboa", "porto"),
    "Czechia": ("czech", "prague", "brno"),
    "Bulgaria": ("bulgaria", "sofia", "plovdiv", "varna"),
    "Hungary": ("hungary", "budapest"),
    "Serbia": ("serbia", "belgrade", "novi sad"),
    "Lithuania": ("lithuania", "vilnius", "kaunas"),
    "Latvia": ("latvia", "riga"),
    "Estonia": ("estonia", "tallinn"),
    "Turkey": ("turkey", "turkiye", "istanbul", "ankara", "izmir"),
    "Georgia": ("georgia", "tbilisi", "batumi"),
    "Armenia": ("armenia", "yerevan"),
    "Kazakhstan": ("kazakhstan", "almaty", "astana"),
    "Israel": ("israel", "tel aviv", "haifa"),
    "United Arab Emirates": ("united arab emirates", "uae", "dubai", "abu dhabi"),
    "United Kingdom": ("united kingdom", "uk ", "london", "manchester", "bristol", "edinburgh", "leeds"),
    "Ireland": ("ireland", "dublin", "cork"),
    "Canada": ("canada", "toronto", "vancouver", "montreal", "ottawa"),
    "India": ("india", "bangalore", "bengaluru", "hyderabad", "pune", "noida", "mumbai", "delhi"),
    "France": ("france", "paris", "lyon", "toulouse"),
    "Italy": ("italy", "milan", "rome", "turin"),
    "Austria": ("austria", "vienna", "wien"),
    "Switzerland": ("switzerland", "zurich", "geneva"),
    "Sweden": ("sweden", "stockholm", "gothenburg"),
    "Norway": ("norway", "oslo"),
    "Denmark": ("denmark", "copenhagen"),
    "Finland": ("finland", "helsinki"),
    "Belgium": ("belgium", "brussels", "antwerp"),
    "Nigeria": ("nigeria", "lagos", "abuja"),
    "Brazil": ("brazil", "sao paulo", "rio de janeiro"),
    "Argentina": ("argentina", "buenos aires"),
    "Mexico": ("mexico", "mexico city", "guadalajara"),
    "Colombia": ("colombia", "bogota", "medellin"),
}
EU_COUNTRIES = {
    "Poland", "Romania", "Germany", "Netherlands", "Spain", "Portugal", "Czechia", "Bulgaria",
    "Hungary", "Serbia", "Lithuania", "Latvia", "Estonia", "Ireland", "France", "Italy",
    "Austria", "Switzerland", "Sweden", "Norway", "Denmark", "Finland", "Belgium", "United Kingdom",
}
TIER_LABELS = {
    1: "Украина, нанимает по профилю",
    2: "украинец за границей",
    3: "Филиппины",
    4: "США",
    5: "остальные",
}
UKRAINIAN_FIRST_NAMES = frozenset("""
olena olha mariia kateryna iryna oksana yuliia yulia viktoriia viktoria andrii andriy oleksii oleksiy
dmytro serhii serhiy nadiia nadia svitlana halyna tetiana tetyana maksym bohdan vitalii artem uliana liliia
mykola pavlo roman taras yana khrystyna lesya ruslana solomiia zoryana ostap yaroslav
ivan petro vasyl volodymyr denys kyrylo nazar orest myroslava liubov valeriia kseniia
""".split())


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


def country_of(text: str) -> str:
    lowered = f" {text.casefold()} "
    for country, aliases in COUNTRY_ALIASES.items():
        for alias in aliases:
            if f" {alias}" in lowered or f"{alias} " in lowered:
                return country
    return ""


def is_recruiter(text: str) -> bool:
    return bool(RECRUITER_WORDS.search(text))


def looks_ukrainian(name: str) -> bool:
    first = (name or "").split()
    if not first:
        return False
    token = first[0].strip(".,").casefold()
    return token in UKRAINIAN_FIRST_NAMES


def tier_of(location: str, headline: str, summary: str, name: str = "") -> int:
    combined = f"{headline} {summary}"
    country = country_of(location) or country_of(headline)
    ukrainian = "ukrain" in combined.casefold() or looks_ukrainian(name)
    if country == "Ukraine":
        return 1
    if country == "Philippines":
        return 2 if "ukrain" in combined.casefold() else 3
    if ukrainian and country:
        return 2
    if country == "United States":
        return 4
    return 5


def card_lines(text: str) -> list[str]:
    return [line.strip() for line in text.split("\n") if line.strip()]


def parse_card(text: str) -> dict:
    lines = card_lines(text)
    name = ""
    degree = ""
    index = -1
    for position, line in enumerate(lines):
        match = re.search(r"•\s*(1st|2nd|3rd\+?)", line)
        if match:
            degree = match.group(1)
            name = re.sub(r"\s*•.*$", "", line).strip()
            index = position
            break
    headline = ""
    location = ""
    summary = ""
    if index >= 0:
        rest = lines[index + 1:]
        if rest:
            headline = rest[0]
            if "·" in headline:
                parts = [part.strip() for part in headline.split("·") if part.strip()]
                if len(parts) >= 2:
                    headline = parts[0]
                    location = parts[-1]
        if not location:
            for line in rest[1:4]:
                if len(line) <= 70 and ("," in line or country_of(line)):
                    location = line
                    break
        for line in rest[1:]:
            if line != location and len(line) > 40:
                summary = line
                break
    return {"name": name, "degree": degree, "headline": headline, "location": location, "summary": summary}


def stack_terms() -> dict[str, int]:
    """Stack keywords and weights; a config file replaces the built-in set."""
    custom = config_lines("SERVER_RUNNER_SCOUT_STACK", CONFIG_DIR / "stack.txt")
    if not custom:
        return dict(STACK_TERMS)
    terms: dict[str, int] = {}
    for line in custom:
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            terms[parts[1].strip().casefold()] = int(parts[0])
        else:
            terms[line.casefold()] = 1
    return terms


def term_pattern(term: str) -> re.Pattern[str]:
    escaped = re.escape(term)
    if len(term) <= 4:
        return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])")
    return re.compile(escaped)


def stack_score(text: str, terms: dict[str, int] | None = None) -> int:
    lowered = text.casefold()
    return sum(weight for term, weight in (terms or stack_terms()).items()
               if term_pattern(term).search(lowered))


def is_hiring_for_stack(text: str, terms: dict[str, int] | None = None) -> bool:
    """True when the card itself says this person is hiring for something in the owner's stack."""
    if not HIRING_WORDS.search(text):
        return False
    lowered = text.casefold()
    return any(term_pattern(term).search(lowered) for term in (terms or stack_terms()))


def note_focus(text: str) -> str:
    if AI_WORDS.search(text):
        return "ai"
    if AZURE_WORDS.search(text):
        return "azure"
    if DOTNET_WORDS.search(text):
        return "dotnet"
    return "generic"


def config_lines(env_name: str, default_path: Path) -> list[str] | None:
    """Read a config file when it exists, so a fresh install can be tuned without code changes."""
    path = Path(os.environ.get(env_name, default_path))
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return [line.strip() for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def note_variants(focus: str) -> tuple[str, ...]:
    custom = config_lines("SERVER_RUNNER_SCOUT_NOTES", CONFIG_DIR / "notes.txt")
    if custom:
        return tuple(custom)
    return NOTES.get(focus) or NOTES["generic"]


def build_note(person: dict, template: str = "", rng: random.Random | None = None) -> str:
    generator = rng or random
    name = (person.get("name") or "there").split()[0]
    if template:
        return template.replace("{name}", name)[:NOTE_LIMIT]
    variants = note_variants(person.get("focus") or "generic")
    return generator.choice(variants).replace("{name}", name)[:NOTE_LIMIT]


def excluded_companies() -> tuple[str, ...]:
    """Companies to never write to: the config file wins when it exists."""
    path = Path(os.environ.get("SERVER_RUNNER_SCOUT_EXCLUSIONS", CONFIG_DIR / "exclusions.txt"))
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return EXCLUDED_COMPANIES
    lines = [line.strip().casefold() for line in text.splitlines()]
    return tuple(line for line in lines if line and not line.startswith("#"))


def is_excluded_company(text: str, companies: tuple[str, ...] | None = None) -> bool:
    lowered = re.sub(r"[\s\-_]+", " ", text.casefold())
    compact = lowered.replace(" ", "")
    return any(
        company in lowered or company.replace(" ", "") in compact
        for company in (companies if companies is not None else excluded_companies())
    )


def candidate_from_card(card: dict, companies: tuple[str, ...] | None = None,
                        terms: dict[str, int] | None = None) -> dict | None:
    parsed = parse_card(card["text"])
    if not parsed["name"] or not is_recruiter(f'{parsed["headline"]} {parsed["summary"]}'):
        return None
    text = f'{parsed["headline"]} {parsed["summary"]}'
    if is_excluded_company(card["text"], companies):
        return None
    tier = tier_of(parsed["location"], parsed["headline"], parsed["summary"], parsed["name"])
    return {
        "profile_url": "https://www.linkedin.com/in/" + card["slug"],
        "slug": card["slug"],
        "name": parsed["name"],
        "headline": parsed["headline"],
        "location": parsed["location"],
        "tier": tier,
        "stack": stack_score(text, terms),
        "hiring": is_hiring_for_stack(text, terms),
        "focus": note_focus(text),
    }


def rank(candidates: list[dict]) -> list[dict]:
    return sorted(candidates, key=lambda item: (item["tier"], -item["stack"], item["name"]))


QUERY_PLAN = (
    ("IT recruiter .NET Ukraine", "technical recruiter C# Kyiv", "IT recruiter Azure Ukraine",
     "IT recruiter Angular Ukraine", "рекрутер .NET Україна"),
    ("Ukrainian IT recruiter Europe", "Ukrainian recruiter .NET Germany", "Ukrainian recruiter USA",
     "Ukrainian IT recruiter Poland"),
    ("IT recruiter .NET Philippines",),
    ("IT recruiter .NET United States",),
)


def search_queries(profile: str = "", limit: int = 14) -> list[str]:
    custom = config_lines("SERVER_RUNNER_SCOUT_QUERIES", CONFIG_DIR / "queries.txt")
    if custom:
        return custom[:limit]
    queries = [query for group in QUERY_PLAN for query in group]
    return queries[:limit]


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
) -> dict:
    current_day = today or date.today()
    if not dry_run and not force and not store.is_due(current_day):
        return {"status": "not_due", "sent": 0, "last_run": str(store.last_run())}
    # Manual runs (--force, --dry-run) wait for the scheduled jobs exactly like the units do.
    with browser_lock():
        # Ask again under the lock: a run that waited here may find that the one before it sent today.
        if not dry_run and not force and not store.is_due(current_day):
            return {"status": "not_due", "sent": 0, "last_run": str(store.last_run())}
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
            for person in ordered:
                if sent >= limit:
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
