"""Pure recruiter-candidate logic: parse search cards, rank people and write invitation notes."""

import os
import random
import re
from pathlib import Path

from runner.browser import linkedin_page as page

NOTE_LIMIT = 300
HIRING_WORDS = re.compile(
    r"\bhiring\b|\bwe are hiring\b|\blooking for\b|\brecruiting for\b|\bopen (?:role|position|vacancy)s?\b"
    r"|\bvacanc(?:y|ies)\b|\bнайма\w*|\bшука\w*|\bв поиске\b|\bищем\b|\bпідбір\b",
    re.IGNORECASE,
)
AI_WORDS = re.compile(r"\bai\b|\bllm\b|\brag\b|openai|machine learning|generative", re.IGNORECASE)
AZURE_WORDS = re.compile(r"azure|devops|kubernetes|terraform", re.IGNORECASE)
DOTNET_WORDS = re.compile(r"\.net|c#|csharp|asp\.net|angular|react|full[- ]?stack", re.IGNORECASE)

# Invitation notes are put together from parts, so recruiters do not get the same text:
# 3 greetings x 4 pitches x 5 closings = 60 notes per focus, and recently sent ones are avoided.
NOTE_GREETINGS = ("Hi {name},", "Hello {name},", "{name}, hi.")
NOTE_PITCHES = {
    "dotnet": (
        "I am a Lead Full-Stack engineer in C#/.NET and Angular with Azure experience, looking for a fully remote role.",
        "I saw you are hiring .NET engineers; I build .NET microservices on Azure with Angular on top.",
        "I am a Senior/Lead .NET developer with an Azure and microservices background, open to remote work.",
        "Most of my recent years went into .NET services on Azure with Angular front ends, and I am looking for a remote team.",
    ),
    "ai": (
        "I build RAG and LLM features on Azure OpenAI and Azure AI Search, with .NET and Python services around them.",
        "I am a Lead engineer running RAG pipelines, embeddings and Azure OpenAI in production.",
        "My recent work is LLM integration and vector search on Azure, on top of .NET backends.",
        "I ship AI features end to end: retrieval, prompts and evaluation on Azure OpenAI, plus the .NET services behind them.",
    ),
    "azure": (
        "I am a Lead .NET engineer working mostly on Azure: Functions, Service Bus, Kubernetes and CI/CD.",
        "I work with .NET, Azure and Terraform day to day, plus Angular on the front end.",
        "I saw your hiring post; I am a Senior .NET engineer with Azure and DevOps experience.",
        "I build and run .NET workloads on Azure, from Service Bus messaging to AKS deployments and pipelines.",
    ),
    "generic": (
        "I am a Lead .NET engineer with Azure, Angular and AI experience, looking for a fully remote role.",
        "I am exploring fully remote engineering roles around .NET, Azure, Angular and RAG work.",
        "I lead .NET teams on Azure and build Angular and AI features, and I am open to remote roles.",
        "I am a hands-on .NET and Azure engineer with Angular and LLM experience, looking for my next remote team.",
    ),
}
NOTE_CLOSINGS = (
    "Would you be open to connecting?",
    "Happy to connect if it fits what you are hiring for.",
    "Would be glad to connect.",
    "If you are hiring, I would be glad to connect.",
    "Glad to connect and hear about the roles you are filling.",
)
# The same notes in Ukrainian, for recruiters in Ukraine (see note_language). Like the English ones
# they describe the author, so they are used only where the English notes are the built-in ones too.
# Ukrainian addresses a person in the vocative case (Олено, not Олена), which a template cannot form
# from any name, so the greeting goes without the name.
NOTE_GREETINGS_UK = ("Вітаю!", "Добрий день!", "Привіт!")
NOTE_PITCHES_UK = {
    "dotnet": (
        "Я Lead .NET-розробник, пишу на C# та Angular, працюю з Azure. Шукаю віддалену роботу.",
        "Шукаю віддалену роботу як Senior або Lead .NET-розробник. Основний стек: C#, Azure, Angular.",
        "Я .NET-розробник рівня Lead: мікросервіси, Azure, Angular. Зараз розглядаю віддалені пропозиції.",
        "Останні роки розробляю .NET-сервіси в Azure і фронтенд на Angular. Шукаю нову віддалену роботу.",
    ),
    "ai": (
        "Я Lead .NET-розробник, останнім часом роблю AI-функції: RAG і LLM на Azure OpenAI. Шукаю віддалену роботу.",
        "Шукаю віддалену роботу на стику .NET та AI. Працюю з Azure OpenAI, RAG і векторним пошуком.",
        "Розробляю на .NET і Python, підключаю LLM до продуктів через Azure OpenAI. Розглядаю віддалені пропозиції.",
        "Я .NET-розробник рівня Lead з досвідом у RAG та Azure OpenAI. Відкритий до віддалених пропозицій.",
    ),
    "azure": (
        "Я Lead .NET-розробник, працюю з Azure: Functions, Service Bus, Kubernetes. Шукаю віддалену роботу.",
        "Шукаю віддалену роботу як Senior або Lead .NET-розробник. Щодня працюю з Azure і Terraform.",
        "Розробляю .NET-сервіси в Azure, працюю з Kubernetes та CI/CD. Розглядаю віддалені пропозиції.",
        "Я .NET-розробник рівня Lead, багато працюю з Azure та DevOps. Відкритий до віддалених пропозицій.",
    ),
    "generic": (
        "Я Lead .NET-розробник, працюю з Azure та Angular. Шукаю віддалену роботу.",
        "Шукаю віддалену роботу як Senior або Lead .NET-розробник.",
        "Я .NET-розробник рівня Lead, маю досвід з Azure, Angular та AI. Розглядаю віддалені пропозиції.",
        "Останні роки розробляю на .NET та Azure. Шукаю нову віддалену роботу.",
    ),
}
NOTE_CLOSINGS_UK = (
    "Буду радий знайомству.",
    "Якщо маєте щось схоже, буду радий поспілкуватися.",
    "Якщо є відповідні вакансії, напишіть, будь ласка.",
    "Буду вдячний, якщо напишете, коли з'явиться щось відповідне.",
    "Якщо з'явиться відповідна вакансія, буду радий поговорити.",
)
ENGLISH = "en"
UKRAINIAN = "uk"
# Recruiters located in Ukraine (tier 1 of tier_of) get the note in Ukrainian. A Ukrainian abroad is told
# apart only by weak signs (a first name common elsewhere too, the word Ukraine), and reads English anyway.
UKRAINIAN_TIERS = (1,)
# How far back sent notes count as used when choosing a new one.
NOTE_REPEAT_DAYS = 30


def own_pitches() -> list[str] | None:
    """Pitches from config or derived from the profile; they replace the author's ones for every focus."""
    return setting_lines("SERVER_RUNNER_SCOUT_PITCHES", "pitches.txt")


def composed_notes(focus: str, language: str = ENGLISH) -> tuple[str, ...]:
    if language == UKRAINIAN:
        greetings, closings = NOTE_GREETINGS_UK, NOTE_CLOSINGS_UK
        pitches = NOTE_PITCHES_UK.get(focus) or NOTE_PITCHES_UK["generic"]
    else:
        greetings, closings = NOTE_GREETINGS, NOTE_CLOSINGS
        pitches = own_pitches() or NOTE_PITCHES.get(focus) or NOTE_PITCHES["generic"]
    return tuple(f"{greeting} {pitch} {closing}"
                 for greeting in greetings for pitch in pitches for closing in closings)


def note_language(person: dict) -> str:
    return UKRAINIAN if person.get("tier") in UKRAINIAN_TIERS else ENGLISH


def note_template_of(note: str, name: str) -> str:
    """The template a sent note came from.

    A known variant that gives exactly this note wins, so a first name such as "Hi" is not mistaken
    for the greeting; otherwise the first occurrence of the first name is put back as {name}.
    """
    first = (name or "there").split()[0]
    for focus in NOTE_PITCHES:
        for language in (ENGLISH, UKRAINIAN):
            for variant in note_variants(focus, language):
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
            if line != location and len(line) > 40:
                summary = line
                break
    return {"name": name, "degree": degree, "headline": headline, "location": location, "summary": summary}


def stack_terms() -> dict[str, int]:
    """Stack keywords and weights; a config file replaces the built-in set."""
    custom = setting_lines("SERVER_RUNNER_SCOUT_STACK", "stack.txt")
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


# Search settings derived from the user's profile by runner/scout/search_profile.py: file -> key.
DERIVED_FILES = {"queries.txt": "queries", "stack.txt": "stack", "harvest.txt": "harvest",
                 "locations.txt": "locations", "pitches.txt": "pitches"}


def derived_dir() -> Path | None:
    """Where derived search settings live; the CLI points it next to the database."""
    value = os.environ.get("SERVER_RUNNER_SCOUT_DERIVED", "")
    return Path(value) if value else None


def setting_lines(env_name: str, name: str) -> list[str] | None:
    """A config file of this name, else the one derived from the profile, else None (built-ins)."""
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


def note_variants(focus: str, language: str = ENGLISH) -> tuple[str, ...]:
    """The note templates for this focus and language.

    Ukrainian ones come from notes-uk.txt, else from the built-in parts; an install with its own
    English notes or pitches but no notes-uk.txt keeps its own English texts for everyone.
    """
    custom = config_lines("SERVER_RUNNER_SCOUT_NOTES", CONFIG_DIR / "notes.txt")
    if language == UKRAINIAN:
        custom_uk = config_lines("SERVER_RUNNER_SCOUT_NOTES_UK", CONFIG_DIR / "notes-uk.txt")
        if custom_uk:
            return tuple(custom_uk)
        if not custom and not own_pitches():
            return composed_notes(focus, UKRAINIAN)
    if custom:
        return tuple(custom)
    return composed_notes(focus)


def build_note(person: dict, template: str = "", rng: random.Random | None = None,
               avoid: dict[str, None] | set[str] | frozenset = frozenset()) -> str:
    """A note for this person from a template not in `avoid` (recently sent, oldest first).

    When every template was used recently, the one used longest ago is taken.
    """
    generator = rng or random
    name = (person.get("name") or "there").split()[0]
    if template:
        return template.replace("{name}", name)[:NOTE_LIMIT]
    variants = note_variants(person.get("focus") or "generic", note_language(person))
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
    custom = setting_lines("SERVER_RUNNER_SCOUT_QUERIES", "queries.txt")
    if custom:
        return custom[:limit]
    queries = [query for group in QUERY_PLAN for query in group]
    return queries[:limit]
