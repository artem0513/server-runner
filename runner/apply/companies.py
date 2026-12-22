"""Applications to chosen companies, on the vacancies they publish through their hiring system.

Greenhouse, Lever, Ashby, Teamtailor and Breezy publish each company's open vacancies as JSON, and
PeopleForce as a plain careers page. The lists are read without the browser; the model judges the
vacancies that match the stack (match.py), and the form filler (sites.py) sends the CV through the
company's own form. Which regions go first, the stack and the daily limit are the owner's choice in
company-search.txt; without that file nothing is sent.
"""

import html
import http.client
import json
import os
import re
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from runner.apply import jobs, match, sites
from runner.apply.store import APPLIED, NEEDS_OWNER, READY, READY_EXTERNAL, Store, role_key
from runner.poster import content

SITE = jobs.COMPANIES_SITE
# Applications a day when the owner names no limit; the timer starts a run every working hour.
DAILY_LIMIT = 5
# New vacancies the model reads per run, and forms tried until one is sent.
MAX_JUDGE = 6
FORM_ATTEMPTS = 4
# A company whose site asked for a step of the owner's gets no other application for this long.
OWNER_STEP_DAYS = 14
TIMEOUT = 20
MAX_BYTES = 12_000_000
READERS = 8
# PeopleForce shows ten vacancies a page.
PEOPLEFORCE_PAGES = 5
# The owner's choices, one "name: value, value" per line (deploy/job-search-questions.sh writes it):
#   regions      the regions of the company list to apply in, most wanted first
#   main         the main words of the stack: vacancies that name one are judged first
#   stack        its other words: a vacancy must name one of either
#   skip         words of job titles that never fit
#   titles       words of job titles to look at, instead of DEFAULT_TITLES
#   daily limit  applications a day
SETTINGS_FILE = jobs.CONFIG_DIR / "apply" / "company-search.txt"
SETTINGS = ("regions", "main", "stack", "skip", "titles", "daily limit")
DEFAULT_TITLES = ("engineer", "developer", "architect", "full stack", "full-stack", "fullstack", "backend", "back-end",
                  "back end", "frontend", "front-end", "tech lead", "technical lead", "techlead", "team lead", "teamlead",
                  "programmer", "розробник", "інженер", "програміст", "архітектор")
# One company per line: region | hiring system | the company's name in its address | company.
# This file replaces the built-in list and may use regions of its own.
COMPANIES_FILE = jobs.CONFIG_DIR / "apply" / "companies.txt"
COMPANIES = """
ua | greenhouse  | nix          | N-iX
ua | greenhouse  | boosta       | Boosta
ua | lever       | eleks        | ELEKS
ua | lever       | kyivstar     | Kyivstar
ua | lever       | ajax         | Ajax Systems
ua | lever       | airslate     | airSlate
ua | lever       | agiliway     | Agiliway
ua | lever-eu    | creatio      | Creatio
ua | ashby       | gr8-tech     | GR8 Tech
ua | ashby       | ideals       | Ideals
ua | ashby       | readdle      | Readdle
ua | ashby       | preply       | Preply
ua | ashby       | solidgate    | Solidgate
ua | ashby       | universe     | Universe
ua | ashby       | holywater    | Holywater
ua | ashby       | obrio        | OBRIO
ua | ashby       | restream     | Restream
ua | teamtailor  | blackbirdlab | Blackbird Lab
ua | teamtailor  | jooble       | Jooble
ua | teamtailor  | headway      | Headway
ua | breezy      | betterme     | BetterMe
ua | breezy      | leobit       | Leobit
ua | breezy      | uptech       | Uptech
ua | breezy      | reface       | Reface
ua | peopleforce | sharpminds   | SharpMinds
ua | peopleforce | altexsoft    | AltexSoft
ua | peopleforce | binariks     | Binariks
ua | peopleforce | inoxoft      | Inoxoft
ua | peopleforce | geniusee     | Geniusee
ua | peopleforce | xenoss       | Xenoss
ua | peopleforce | intersog     | Intersog
ua | peopleforce | strimco      | Strimco
ua | peopleforce | zfort        | Zfort Group
ua | peopleforce | codeit       | CodeIT
ua | peopleforce | elogic       | Elogic
ua | peopleforce | kitsoft      | Kitsoft
ua | peopleforce | techiia      | TECHIIA
ua | peopleforce | checkbox     | Checkbox
ua | peopleforce | evo          | EVO
ua | peopleforce | competera    | Competera
ua | peopleforce | helsi        | Helsi
eu | ashby       | uipath       | UiPath
eu | greenhouse  | betsson      | Betsson Group
eu | greenhouse  | solita       | Solita
eu | greenhouse  | trivago      | trivago
eu | ashby       | mollie       | Mollie
eu | ashby       | trainline    | Trainline
eu | lever       | mendix       | Mendix
eu | lever       | farfetch     | Farfetch
eu | lever-eu    | siteimprove  | Siteimprove
eu | lever-eu    | olx          | OLX
eu | teamtailor  | templafy     | Templafy
eu | teamtailor  | tibber       | Tibber
eu | teamtailor  | levi9        | Levi9
"""
BOARD = re.compile(r"[a-z0-9][a-z0-9-]*")
REGION = re.compile(r"[\w-]+")


def words(values) -> re.Pattern:
    """Any of these words on its own, in any case, also in the plural; ".NET" is found in "ASP.NET" too."""
    parts = []
    for value in values:
        body = r"\s+".join(re.escape(part) for part in value.split())
        parts.append((r"(?<!\w)" if value[0].isalnum() else "") + body + (r"s?(?!\w)" if value[-1].isalnum() else ""))
    return re.compile("|".join(parts) or r"(?!)", re.IGNORECASE)


def settings() -> dict | None:
    """The owner's choices; None, with the reason logged, when there are none to work with."""
    try:
        text = SETTINGS_FILE.read_text(encoding="utf-8")
    except OSError:
        jobs.log(f"{SETTINGS_FILE} is missing: run deploy/job-search-questions.sh or write it (see README)")
        return None
    found = {name: [] for name in SETTINGS}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        # A comment may follow the values; the "#" of "C#" has no space before it.
        name, _, value = re.split(r"\s#\s", line)[0].partition(":")
        name = " ".join(name.split()).casefold()
        if name not in found:
            jobs.log(f"skipped a line of {SETTINGS_FILE.name}: {line.strip()[:80]}")
            continue
        found[name] = [part.strip() for part in value.split(",") if part.strip()]
    if not found["regions"] or not found["main"]:
        jobs.log(f"{SETTINGS_FILE} names no regions or no main word of the stack; nothing is sent")
        return None
    limit = found["daily limit"][0] if found["daily limit"] else ""
    return {"regions": [region.casefold() for region in found["regions"]], "main": words(found["main"]),
            "stack": words(found["main"] + found["stack"]), "skip": words(found["skip"]),
            "titles": words(found["titles"] or DEFAULT_TITLES),
            "daily_limit": int(limit) if limit.isdigit() else DAILY_LIMIT}


def companies(regions: list[str]) -> list[dict]:
    """The listed companies of these regions, in the regions' order."""
    try:
        text = COMPANIES_FILE.read_text(encoding="utf-8")
    except OSError:
        text = COMPANIES
    found = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 4 or not REGION.fullmatch(parts[0]) or parts[1] not in BOARDS or not BOARD.fullmatch(parts[2]):
            jobs.log(f"skipped a line of the company list: {line.strip()[:80]}")
            continue
        if parts[0].casefold() in regions:
            found.append({"priority": regions.index(parts[0].casefold()) + 1, "system": parts[1], "board": parts[2],
                          "company": parts[3]})
    return sorted(found, key=lambda item: item["priority"])


def _get(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": sites.USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return response.read(MAX_BYTES).decode("utf-8", "replace")


def plain(markup: str) -> str:
    """The readable text of a piece of HTML, one line per block."""
    text = re.sub(r"<(script|style|head)\b.*?</\1>", " ", html.unescape(markup or ""), flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<(br|/p|/li|/h\d|/div)\b[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    lines = (re.sub(r"\s+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


# Each reader returns the company's vacancies: url (its address without the part made of the title, so a
# reworded title is still the same vacancy), apply (where its form is), title, location, and text; a list
# without descriptions gives the page to read instead.

def _address(url: str) -> str:
    return re.sub(r"(/(?:jobs|v|p)/[0-9a-f]{4,})-[^/?#]*$", r"\1", url)


def _greenhouse(board: str) -> list[dict]:
    data = json.loads(_get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true"))
    return [{"url": f"https://boards.greenhouse.io/{board}/jobs/{job['id']}",
             "apply": f"https://boards.greenhouse.io/embed/job_app?for={board}&token={job['id']}",
             "title": job.get("title", ""), "location": (job.get("location") or {}).get("name", ""),
             "text": plain(job.get("content", ""))} for job in data["jobs"]]


def _lever(board: str, host: str = "api.lever.co") -> list[dict]:
    found = []
    for job in json.loads(_get(f"https://{host}/v0/postings/{board}?mode=json")):
        lists = "\n".join(f"{part.get('text', '')}\n{plain(part.get('content', ''))}" for part in job.get("lists") or [])
        place = job.get("categories") or {}
        found.append({"url": job["hostedUrl"], "apply": job["applyUrl"], "title": job.get("text", ""),
                      "location": ", ".join(place.get("allLocations") or [place.get("location") or ""])
                                  + (f" ({job['workplaceType']})" if job.get("workplaceType") else ""),
                      "text": "\n".join(filter(None, (job.get("descriptionPlain"), lists, job.get("additionalPlain"))))})
    return found


def _lever_eu(board: str) -> list[dict]:
    return _lever(board, "api.eu.lever.co")


def _ashby(board: str) -> list[dict]:
    data = json.loads(_get(f"https://api.ashbyhq.com/posting-api/job-board/{board}"))
    found = []
    for job in data["jobs"]:
        places = [job.get("location") or "", *(place.get("location") or "" for place in job.get("secondaryLocations") or [])]
        found.append({"url": job["jobUrl"], "apply": job["applyUrl"], "title": job.get("title", ""),
                      "location": ", ".join(filter(None, places)) + (" (remote)" if job.get("isRemote") else ""),
                      "text": job.get("descriptionPlain") or ""})
    return found


def _teamtailor(board: str) -> list[dict]:
    data = json.loads(_get(f"https://{board}.teamtailor.com/jobs.json"))
    found = []
    for job in data["items"]:
        posting = job.get("_jobposting") or {}
        places = [(place.get("address") or {}) for place in posting.get("jobLocation") or []]
        found.append({"url": _address(job["url"]), "apply": job["url"].rstrip("/") + "/applications/new",
                      "title": job.get("title", ""),
                      "location": ", ".join(filter(None, (f"{place.get('addressLocality') or ''} "
                                                          f"{place.get('addressCountry') or ''}".strip() for place in places)))
                                  + (" (remote)" if posting.get("jobLocationType") else ""),
                      "text": plain(job.get("content_html", ""))})
    return found


def _breezy(board: str) -> list[dict]:
    return [{"url": _address(job["url"]), "page": job["url"], "apply": job["url"].rstrip("/") + "/apply",
             "title": job.get("name", ""),
             "location": (job.get("location") or {}).get("name", "")
                         + (" (remote)" if (job.get("location") or {}).get("is_remote") else ""), "text": ""}
            for job in json.loads(_get(f"https://{board}.breezy.hr/json"))]


def _peopleforce(board: str) -> list[dict]:
    base, found = f"https://{board}.peopleforce.io", {}
    for number in range(1, PEOPLEFORCE_PAGES + 1):
        page = _get(f"{base}/careers?page={number}")
        links = re.findall(r'href="(?:https://[^"/]+)?(/careers/v/[\w%.-]+)"[^>]*>(.*?)</a>', page, re.DOTALL)
        fresh = {f"{base}{path}": plain(title) for path, title in links if plain(title)}
        if not fresh.keys() - found.keys():
            break
        found.update(fresh)
    return [{"url": _address(url), "page": url, "apply": url, "title": title, "location": "", "text": ""}
            for url, title in found.items()]


BOARDS = {"greenhouse": _greenhouse, "lever": _lever, "lever-eu": _lever_eu, "ashby": _ashby,
          "teamtailor": _teamtailor, "breezy": _breezy, "peopleforce": _peopleforce}


# What a board that is down, slow, cut off or changed raises.
BOARD_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException)


def openings(item: dict, wanted: dict) -> tuple[set[str] | None, list[dict]]:
    """The addresses of all the company's vacancies, and those with a title the owner looks for; None and
    none, with a log line, when its list cannot be read."""
    try:
        listed = BOARDS[item["system"]](item["board"])
        fitting = [{**vacancy, "company": item["company"], "priority": item["priority"]} for vacancy in listed
                   if wanted["titles"].search(vacancy["title"]) and not wanted["skip"].search(vacancy["title"])
                   and sites.https_url(vacancy["url"]) and sites.https_url(vacancy["apply"])]
        # An empty list is as likely a page that changed as a company without vacancies: nothing is closed on it.
        return {vacancy["url"] for vacancy in listed} or None, fitting
    except BOARD_ERRORS as error:
        jobs.log(f"{item['company']}: the list of vacancies could not be read ({str(error)[:120]})")
        return None, []


def follow_boards(store: Store, boards: dict[str, set[str] | None], fitting: list[dict]) -> None:
    """Take vacancies out of the queue that the company closed, or whose company left the list, and put
    back the ones that are listed again."""
    for vacancy in fitting:
        store.move(vacancy["url"], "closed", READY_EXTERNAL, vacancy["apply"])
    for row in store.ready(SITE, READY_EXTERNAL):
        if row["company"] not in boards:
            store.move(row["url"], READY_EXTERNAL, "closed", "the company is no longer in the list")
        elif boards[row["company"]] is not None and row["url"] not in boards[row["company"]]:
            store.move(row["url"], READY_EXTERNAL, "closed", "the company no longer lists it")


def discover(store: Store, wanted: dict) -> list[dict] | None:
    """Up to MAX_JUDGE new vacancies in the owner's stack: by region, then the main words of the stack first,
    then company by company in turn; None when the list has no company for these regions."""
    chosen = [item for item in companies(wanted["regions"])
              if not jobs.skip_reason(store, f"{item['company']} {item['board']}", "", SITE)]
    for number, region in enumerate(wanted["regions"], 1):
        if all(item["priority"] != number for item in chosen):
            jobs.log(f"the list has no company for the region {region!r}")
    if not chosen:
        return None
    with ThreadPoolExecutor(READERS) as pool:
        read = list(pool.map(lambda item: openings(item, wanted), chosen))
    boards: dict[str, set[str] | None] = {}
    for item, (addresses, _) in zip(chosen, read):
        # A company may have two boards; one that could not be read leaves its vacancies alone.
        known = boards.get(item["company"], set())
        boards[item["company"]] = None if addresses is None or known is None else known | addresses
    follow_boards(store, boards, [vacancy for _, fitting in read for vacancy in fitting])
    matching = []
    for vacancy in (vacancy for _, fitting in read for vacancy in fitting):
        if store.known(vacancy["url"]):
            continue
        if not vacancy["text"]:
            try:
                vacancy["text"] = plain(_get(vacancy.get("page") or vacancy["url"]))
            except BOARD_ERRORS as error:
                jobs.log(f"{vacancy['company']}: {vacancy['title']} could not be read ({str(error)[:120]})")
                continue
            if not wanted["stack"].search(f"{vacancy['title']}\n{vacancy['text']}"):
                # Logged, so the page is not read again every hour.
                store.record(vacancy["url"], SITE, vacancy["company"], vacancy["title"], "unfit", "another stack",
                             only_new=True)
        if wanted["stack"].search(f"{vacancy['title']}\n{vacancy['text']}"):
            matching.append(vacancy)
    matching.sort(key=lambda vacancy: not wanted["main"].search(f"{vacancy['title']}\n{vacancy['text']}"))
    # Companies take turns: the one with the fewest applications so far goes first, whatever the list order.
    turns = Counter(role_key(row["company"], "") for row in store.with_status((*APPLIED, READY, READY_EXTERNAL)))
    for vacancy in matching:
        vacancy["turn"] = turns[role_key(vacancy["company"], "")]
        turns[role_key(vacancy["company"], "")] += 1
    matching.sort(key=lambda vacancy: (vacancy["priority"],
                                       not wanted["main"].search(f"{vacancy['title']}\n{vacancy['text']}"),
                                       vacancy["turn"]))
    applied = {role_key(row["company"], row["title"]) for row in store.with_status(APPLIED)}
    # The same role in another city waits, unlogged, for what comes of the first one.
    waiting = {role_key(row["company"], row["title"]) for row in store.with_status((READY, READY_EXTERNAL))}
    picked = []
    for vacancy in matching:
        if len(picked) >= MAX_JUDGE:
            break
        same = role_key(vacancy["company"], vacancy["title"])
        if same in applied:
            store.record(vacancy["url"], SITE, vacancy["company"], vacancy["title"], "duplicate",
                         "the same role already has an application", only_new=True)
        elif same not in waiting:
            waiting.add(same)
            picked.append({**vacancy, "text": f"Location: {vacancy['location'] or 'see the text'}\n\n{vacancy['text']}"})
    return picked


def judge(store: Store, api_key: str, facts: dict, vacancies: list[dict]) -> None:
    for vacancy in vacancies:
        try:
            verdict = match.judge(api_key, facts["profile"], facts["resume"], vacancy, facts["answers"])
        except (content.LLMError, OSError) as error:
            jobs.log(f"could not judge {vacancy['url']}: {error}")
            continue
        fit = match.is_fit(verdict)
        reason = vacancy["apply"] if fit else f"fit {verdict['fit']}: {verdict['reason']}"
        store.record(vacancy["url"], SITE, vacancy["company"], vacancy["title"], READY_EXTERNAL if fit else "unfit",
                     reason, verdict["letter"], priority=vacancy["priority"], location=(vacancy["location"] or "")[:200], only_new=True)
        jobs.log(f"{'ready' if fit else 'unfit'}: {vacancy['company']} | {vacancy['title']} "
                 f"({verdict['fit']}, {verdict['reason'][:120]})")


def run(args) -> int:
    """Find and judge new vacancies, then send the CV to the first one whose form goes through."""
    wanted = settings()
    if wanted is None:
        return 1
    args.daily_limit = wanted["daily_limit"] if args.daily_limit is None else args.daily_limit
    store = Store(jobs.DB_FILE)
    facts = sites.load_facts()
    if facts is None or not os.access(jobs.RESUME_FILE, os.R_OK):
        jobs.log(f"the CV ({jobs.RESUME_FILE}), the profile or the owner's e-mail ({sites.CONTACTS_FILE}) is missing")
        return 1
    if store.sent_since(SITE, jobs.day_start()) >= args.daily_limit:
        jobs.log(f"daily limit reached: {args.daily_limit} applications to companies today")
        return 0
    api_key = content.read_api_key(jobs.key_file())
    vacancies = discover(store, wanted)
    if vacancies is None:
        return 1
    judge(store, api_key, facts, vacancies)
    def wait(row: dict) -> bool:
        return role_key(row["company"], "") in {
            role_key(asked["company"], "") for asked in store.with_status((NEEDS_OWNER,))
            if asked["updated_ts"] > time.time() - OWNER_STEP_DAYS * 86400}

    for _ in range(FORM_ATTEMPTS):
        candidate = sites.next_ready(store, SITE, wait)
        if candidate is None:
            jobs.log("no company vacancy fits this run")
            return 0
        sites.send_external(store, api_key, facts, candidate, args, SITE)
        # Nothing was sent, or the site waits for the owner: the next vacancy is tried. Everything else ends
        # the run.
        if store.status(candidate["url"]) not in ("failed", NEEDS_OWNER):
            return 0
    return 0
