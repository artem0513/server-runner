"""Pure recruiter-candidate logic: parse search cards, rank people and write invitation notes."""

import functools
import os
import random
import re
import sys
from pathlib import Path

from runner.browser import linkedin_page as page

NOTE_LIMIT = 300
HIRING_WORDS = re.compile(
    r"\bhiring\b|\bwe are hiring\b|\blooking for\b|\brecruiting for\b|\bopen (?:role|position|vacancy)s?\b"
    r"|\bvacanc(?:y|ies)\b|\bнайма\w*|\bшука\w*|\bв поиске\b|\bищем\b|\bпідбір\b",
    re.IGNORECASE,
)

# Invitation notes are put together from parts, so recruiters do not get the same text:
NOTE_GREETINGS = ("Hi {name},", "Hello {name},", "Hey {name},")
NOTE_PITCHES = (
    "I came across your profile and decided to add you.",
    "I came across your profile and thought I'd add you.",
    "I saw your profile and decided to add you.",
    "I found your profile and decided to add you here.",
)
NOTE_CLOSINGS = (
    "Let's stay in touch, maybe we'll work together some day 🙂",
    "Let's keep in touch, maybe we'll work together some day 🙂",
    "Let's stay in touch, maybe one day we'll work together 🙂",
    "Let's keep in touch, maybe we'll get to work together one day 🙂",
    "Let's stay in touch, who knows, maybe we'll work together some day 🙂",
)
ENGLISH = "en"
LANGUAGE_CODE = re.compile(r"[a-z]{2}")
ANSWERS = {
    "courtesy": "Thanks for your reply! Let's stay in touch 🙂",
    "vacancy": "Thanks for your message! Here is my CV, I'll write back in more detail a bit later 🙂",
    "other": "Thanks for your message! I'll write back in more detail a bit later.",
}
# How far back sent notes count as used when choosing a new one.
NOTE_REPEAT_DAYS = 30


def own_pitches() -> list[str] | None:
    return setting_lines("SERVER_RUNNER_SCOUT_PITCHES", "pitches.txt")


def composed_notes() -> tuple[str, ...]:
    pitches = own_pitches() or NOTE_PITCHES
    return tuple(f"{greeting} {pitch} {closing}"
                 for greeting in NOTE_GREETINGS for pitch in pitches for closing in NOTE_CLOSINGS)


def note_language(person: dict) -> str:
    headline = person.get("headline", "")
    home = country_of(person.get("location", "")) or country_of(headline)
    text = f'{headline} {person.get("summary", "")}'
    for (country, abroad), language in note_languages().items():
        if is_from(country, abroad, home, text, person.get("name", "")):
            return language
    return ENGLISH


def answer_texts() -> dict[str, dict[str, str]]:
    texts = {kind: {ENGLISH: text} for kind, text in ANSWERS.items()}
    for line in config_lines("SERVER_RUNNER_SCOUT_ANSWERS", CONFIG_DIR / "answers.txt") or []:
        name, _, value = line.partition(":")
        kind, _, language = " ".join(name.split()).casefold().partition(" ")
        text = " ".join(value.split())
        if kind in texts and LANGUAGE_CODE.fullmatch(language) and text:
            texts[kind][language] = text
        else:
            report_once(f"skipped a line of answers.txt: {line[:80]}")
    return texts


def note_template_of(note: str, name: str) -> str:
    """The template a sent note came from.

    A known variant that gives exactly this note wins, so a first name such as "Hi" is not mistaken
    for the greeting; otherwise the first occurrence of the first name is put back as {name}.
    """
    first = (name or "there").split()[0]
    for language in (ENGLISH, *note_languages().values()):
        for variant in note_variants(language):
            if variant.replace("{name}", first)[:NOTE_LIMIT] == note:
                return variant
    return note.replace(first, "{name}", 1)


def remember_note(used: dict[str, None], template: str) -> None:
    """Mark a template as the most recently used one (dict order is oldest first)."""
    used.pop(template, None)
    used[template] = None


# Server config of the scout feature; each file can be pointed elsewhere by its own variable.
CONFIG_DIR = Path("/etc/server-runner/scout")

# Empty by default: the real list lives in CONFIG_DIR / "exclusions.txt".
EXCLUDED_COMPANIES: tuple[str, ...] = ()

RECRUITER_WORDS = re.compile(
    r"recruit|recrut|reclut|rekrut|talent|sourcer|headhunt|hr manager|people partner|рекрут|підбір|подбор|найм",
    re.IGNORECASE,
)
COUNTRY_ALIASES = {
    "Ukraine": ("ukraine", "ukraina", "україна", "украина", "київ", "киев", "kyiv", "kiev", "lviv", "львів",
                "odesa", "одеса", "kharkiv", "харків", "харьков", "dnipro", "дніпро", "днепр", "zaporizhzhia"),
    "Philippines": ("philippines", "pilipinas", "manila", "cebu", "davao", "quezon"),
    "United States": ("united states", "usa", "u.s.", "california", "new york", "texas", "florida",
                      "illinois", "washington", "boston", "chicago", "austin", "seattle", "atlanta", "denver"),
    "Poland": ("poland", "polska", "warsaw", "krakow", "kraków", "wroclaw", "wrocław", "poznan", "poznań",
               "gdansk", "gdańsk"),
    "Romania": ("romania", "bucharest", "cluj", "timisoara", "timișoara", "iasi", "iași", "brasov", "brașov"),
    "Germany": ("germany", "deutschland", "berlin", "munich", "munchen", "münchen", "hamburg", "frankfurt",
                "cologne", "köln"),
    "Netherlands": ("netherlands", "amsterdam", "rotterdam", "utrecht", "eindhoven", "hague"),
    "Spain": ("spain", "espana", "españa", "madrid", "barcelona", "valencia"),
    "Portugal": ("portugal", "lisbon", "lisboa", "porto"),
    "Czechia": ("czech", "prague", "brno"),
    "Bulgaria": ("bulgaria", "sofia", "plovdiv", "varna"),
    "Hungary": ("hungary", "budapest"),
    "Serbia": ("serbia", "belgrade", "novi sad"),
    "Lithuania": ("lithuania", "vilnius", "kaunas"),
    "Latvia": ("latvia", "riga"),
    "Estonia": ("estonia", "tallinn"),
    "Turkey": ("turkey", "turkiye", "türkiye", "istanbul", "ankara", "izmir"),
    "Georgia": ("georgia", "tbilisi", "batumi"),
    "Armenia": ("armenia", "yerevan"),
    "Kazakhstan": ("kazakhstan", "almaty", "astana"),
    "Israel": ("israel", "tel aviv", "haifa"),
    "United Arab Emirates": ("united arab emirates", "uae", "dubai", "abu dhabi"),
    "United Kingdom": ("united kingdom", "uk ", "london", "manchester", "bristol", "edinburgh", "leeds"),
    "Ireland": ("ireland", "dublin", "cork"),
    "Canada": ("canada", "toronto", "vancouver", "montreal", "montréal", "ottawa"),
    "India": ("india", "bangalore", "bengaluru", "hyderabad", "pune", "noida", "mumbai", "delhi"),
    "France": ("france", "paris", "lyon", "toulouse"),
    "Italy": ("italy", "milan", "rome", "turin"),
    "Austria": ("austria", "vienna", "wien"),
    "Switzerland": ("switzerland", "zurich", "zürich", "geneva"),
    "Sweden": ("sweden", "stockholm", "gothenburg"),
    "Norway": ("norway", "oslo"),
    "Denmark": ("denmark", "copenhagen"),
    "Finland": ("finland", "helsinki"),
    "Belgium": ("belgium", "brussels", "antwerp"),
    "Nigeria": ("nigeria", "lagos", "abuja"),
    "Brazil": ("brazil", "sao paulo", "são paulo", "rio de janeiro"),
    "Argentina": ("argentina", "buenos aires"),
    "Mexico": ("mexico", "méxico", "mexico city", "guadalajara"),
    "Colombia": ("colombia", "bogota", "bogotá", "medellin", "medellín"),
    "Slovakia": ("slovakia", "bratislava"),
    "Moldova": ("moldova", "chisinau", "chișinău"),
    "Croatia": ("croatia", "zagreb"),
    "Slovenia": ("slovenia", "ljubljana"),
    "Greece": ("greece", "athens", "thessaloniki"),
    "Cyprus": ("cyprus", "limassol", "nicosia"),
    "Australia": ("australia", "sydney", "melbourne"),
}
EU_COUNTRIES = {
    "Poland", "Romania", "Germany", "Netherlands", "Spain", "Portugal", "Czechia", "Bulgaria",
    "Hungary", "Serbia", "Lithuania", "Latvia", "Estonia", "Ireland", "France", "Italy",
    "Austria", "Switzerland", "Sweden", "Norway", "Denmark", "Finland", "Belgium", "United Kingdom",
}
NATIONALITIES = {
    "Ukraine": "Ukrain", "Philippines": "Filipin", "United States": "American", "Poland": "Polish",
    "Germany": "German", "Netherlands": "Dutch", "Spain": "Spanish", "Portugal": "Portuguese", "Czechia": "Czech",
    "Hungary": "Hungarian", "Turkey": "Turkish", "Kazakhstan": "Kazakh", "United Arab Emirates": "Emirati",
    "United Kingdom": "British", "Ireland": "Irish", "Canada": "Canadian", "France": "French", "Italy": "Italian",
    "Switzerland": "Swiss", "Sweden": "Swedish", "Norway": "Norwegian", "Denmark": "Danish", "Finland": "Finnish",
    "Belgium": "Belgian", "Argentina": "Argentin", "Mexico": "Mexican", "Slovakia": "Slovak", "Greece": "Greek",
    "Cyprus": "Cypriot",
}
FLAG = re.compile("[\U0001F1E6-\U0001F1FF]{2}")
UKRAINIAN_WRITING = re.compile("[їєґ]|украин", re.IGNORECASE)
UKRAINIAN_FIRST_NAMES = frozenset("""
olena olha mariia kateryna iryna oksana yuliia yulia viktoriia viktoria andrii andriy oleksii oleksiy
dmytro serhii serhiy nadiia nadia svitlana halyna tetiana tetyana maksym bohdan vitalii artem uliana liliia
mykola pavlo roman taras yana khrystyna lesya ruslana solomiia zoryana ostap yaroslav
ivan petro vasyl volodymyr denys kyrylo nazar orest myroslava liubov valeriia kseniia
nataliia yevheniia yevhen oleksandr oleksandra oleh ihor yurii liudmyla daryna vladyslav vladyslava mykhailo
олена марія катерина ірина оксана юлія вікторія світлана тетяна наталія анастасія олександра дарина надія лілія
валерія ксенія соломія зоряна андрій олексій олександр дмитро сергій віталій микола павло петро тарас василь
володимир ігор юрій михайло
""".split())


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


def comes_from(country: str, home: str, text: str, name: str) -> bool:
    if any(word.casefold() in text.casefold() for word in (country, NATIONALITIES.get(country, country))):
        return True
    if country != "Ukraine":
        return False
    profile = f"{name} {text}"
    if "🇺🇦" in FLAG.findall(profile) or UKRAINIAN_WRITING.search(profile):
        return True
    return home != "Philippines" and looks_ukrainian(name)


def is_from(country: str, abroad: bool, home: str, text: str, name: str) -> bool:
    if not abroad:
        return home == country
    return bool(home) and home != country and comes_from(country, home, text, name)


def tier_of(location: str, headline: str, summary: str, name: str = "") -> int:
    home = country_of(location) or country_of(headline)
    priority = country_priority()
    for tier, (country, abroad) in enumerate(priority, start=1):
        if is_from(country, abroad, home, f"{headline} {summary}", name):
            return tier
    return len(priority) + 1


def card_lines(text: str) -> list[str]:
    return [line.strip() for line in text.split("\n") if line.strip()]


def parse_card(text: str) -> dict:
    lines = card_lines(text)
    name = ""
    degree = ""
    index = -1
    for position, line in enumerate(lines):
        match = re.search(page.DEGREE_PATTERN, line)
        if match:
            degree = match.group(1)
            name = re.split(page.DEGREE_MARKS, line)[0].strip()
            # LinkedIn now renders the name and the degree on separate lines.
            if not name and position > 0:
                name = lines[position - 1].strip()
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
            if line != location and len(line) > 40 and "mutual connection" not in line:
                summary = line
                break
    return {"name": name, "degree": degree, "headline": headline, "location": location, "summary": summary}


def stack_terms() -> dict[str, int]:
    terms: dict[str, int] = {}
    for line in setting_lines("SERVER_RUNNER_SCOUT_STACK", "stack.txt") or []:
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


# Search settings derived from the user's profile by runner/scout/search_profile.py: file -> key.
DERIVED_FILES = {"queries.txt": "queries", "stack.txt": "stack", "harvest.txt": "harvest",
                 "locations.txt": "locations", "pitches.txt": "pitches"}


def derived_dir() -> Path | None:
    """Where derived search settings live; the CLI points it next to the database."""
    value = os.environ.get("SERVER_RUNNER_SCOUT_DERIVED", "")
    return Path(value) if value else None


def setting_lines(env_name: str, name: str) -> list[str] | None:
    """A config file of this name, else the one derived from the profile, else None."""
    custom = config_lines(env_name, CONFIG_DIR / name)
    if custom:
        return custom
    directory = derived_dir()
    return read_lines(directory / name) if directory else None


def config_lines(env_name: str, default_path: Path) -> list[str] | None:
    """Read a config file when it exists, so a fresh install can be tuned without code changes."""
    return read_lines(Path(os.environ.get(env_name, default_path)))


def read_lines(path: Path) -> list[str] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return [line.strip() for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


@functools.lru_cache(maxsize=None)
def report_once(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def keyed_values(lines: list[str], names: tuple[str, ...], source: str) -> dict[str, list[str]]:
    found = {name: [] for name in names}
    for line in lines:
        # A comment may follow the values; the "#" of "C#" has no space before it.
        name, _, value = re.split(r"\s#\s", line)[0].partition(":")
        name = " ".join(name.split()).casefold()
        if name not in found:
            report_once(f"skipped a line of {source}: {line[:80]}")
            continue
        found[name] = [" ".join(part.split()) for part in value.split(",") if part.strip()]
    return found


def recruiter_settings() -> dict[str, list[str]]:
    lines = config_lines("SERVER_RUNNER_SCOUT_RECRUITERS", CONFIG_DIR / "recruiters.txt")
    return keyed_values(lines or [], ("priority", "notes"), "recruiters.txt")


def country_priority() -> list[tuple[str, bool]]:
    order = []
    for entry in recruiter_settings()["priority"]:
        country = country_of(entry)
        if country:
            order.append((country, entry.casefold().endswith(" abroad")))
        else:
            report_once(f"unknown country in the priority of recruiters.txt: {entry[:80]}")
    return order


def note_languages() -> dict[tuple[str, bool], str]:
    languages = {}
    for entry in recruiter_settings()["notes"]:
        place, _, language = entry.casefold().rpartition(" ")
        country = country_of(place)
        if country and LANGUAGE_CODE.fullmatch(language):
            languages[country, place.endswith(" abroad")] = language
        else:
            report_once(f"no country with a language code in the notes of recruiters.txt: {entry[:80]}")
    return languages


def note_variants(language: str = ENGLISH) -> tuple[str, ...]:
    custom = None
    if language != ENGLISH:
        custom = config_lines(f"SERVER_RUNNER_SCOUT_NOTES_{language.upper()}", CONFIG_DIR / f"notes-{language}.txt")
    custom = custom or config_lines("SERVER_RUNNER_SCOUT_NOTES", CONFIG_DIR / "notes.txt")
    return tuple(custom) if custom else composed_notes()


def build_note(person: dict, template: str = "", rng: random.Random | None = None,
               avoid: dict[str, None] | set[str] | frozenset = frozenset()) -> str:
    """A note for this person from a template not in `avoid` (recently sent, oldest first).

    When every template was used recently, the one used longest ago is taken.
    """
    generator = rng or random
    name = (person.get("name") or "there").split()[0]
    if template:
        return template.replace("{name}", name)[:NOTE_LIMIT]
    variants = note_variants(note_language(person))
    fresh = [variant for variant in variants if variant not in avoid]
    if fresh:
        chosen = generator.choice(fresh)
    else:
        order = {used: position for position, used in enumerate(avoid)}
        chosen = min(variants, key=lambda variant: order.get(variant, -1))
    return chosen.replace("{name}", name)[:NOTE_LIMIT]


def notes_mode() -> str:
    """Who gets an invitation note: every recruiter, only those visibly hiring, or nobody.

    The file /etc/server-runner/scout/notes-mode.txt holds one word: all, hiring or none.
    """
    path = Path(os.environ.get("SERVER_RUNNER_SCOUT_NOTES_MODE", CONFIG_DIR / "notes-mode.txt"))
    try:
        value = path.read_text(encoding="utf-8").strip().casefold()
    except OSError:
        return "all"
    return value if value in ("all", "hiring", "none") else "all"


def wants_note(person: dict) -> bool:
    mode = notes_mode()
    if mode == "none":
        return False
    if mode == "hiring":
        return bool(person.get("hiring"))
    return True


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
        "profile_url": page.PROFILE_URL.format(slug=card["slug"]),
        "slug": card["slug"],
        "name": parsed["name"],
        "headline": parsed["headline"],
        "location": parsed["location"],
        "summary": parsed["summary"],
        "tier": tier,
        "stack": stack_score(text, terms),
        "hiring": is_hiring_for_stack(text, terms),
    }


def rank(candidates: list[dict]) -> list[dict]:
    return sorted(candidates, key=lambda item: (item["tier"], -item["stack"], item["name"]))


def search_queries(profile: str = "", limit: int = 14) -> list[str]:
    return (setting_lines("SERVER_RUNNER_SCOUT_QUERIES", "queries.txt") or [])[:limit]
