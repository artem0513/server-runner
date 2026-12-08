"""Applications on a company's own site, for DOU vacancies whose Apply button links out.

The browser opens the apply link and the form filler (runner/apply/filler.py) fills and sends the
form, with the model choosing each step and the code checking it. The vacancy is logged as "unconfirmed" right before the final click, so a crash after
it never leads to a second application.
"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from runner.apply import filler, jobs, match
from runner.apply.store import EXTERNAL, READY, READY_EXTERNAL, Store
from runner.browser import cdp, dou
from runner.browser.lock import browser_lock
from runner.poster import content

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) server-runner job search"
TIMEOUT = 30
# New vacancies the model judges per run.
MAX_JUDGE = 4
ANSWERS_FILE = jobs.CONFIG_DIR / "apply" / "answers.md"
CONTACTS_FILE = jobs.DATA_DIR / "contacts.json"
# Apply links that lead to a chat, an e-mail or a site where the owner chose not to apply automatically.
NOT_A_FORM = re.compile(r"(^|\.)(t\.me|telegram\.me|telegram\.org|wa\.me|whatsapp\.com|linkedin\.com|djinni\.co)$",
                        re.IGNORECASE)


def load_facts() -> dict | None:
    """CV, profile, the owner's answers and contact details; None when the CV or profile is missing."""
    resume = match.resume_text(jobs.RESUME_FILE)
    try:
        profile = jobs.PROFILE_FILE.read_text(encoding="utf-8")
    except OSError:
        profile = ""
    if not resume or not profile:
        return None
    try:
        answers = ANSWERS_FILE.read_text(encoding="utf-8")
    except OSError:
        answers = ""
    try:
        saved = json.loads(CONTACTS_FILE.read_text(encoding="utf-8"))
        contacts = "\n".join(str(line) for line in saved.get("text", []))
        contacts += "\n" + "\n".join(saved.get("mail", []))
    except (OSError, ValueError, AttributeError):
        contacts = ""
    return {"resume": resume, "profile": profile, "answers": answers, "contacts": contacts.strip()}


def https_url(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url or "")
    except ValueError:
        return ""
    if parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
        return ""
    return url


def resolve(link: str) -> str:
    """Where a redirecting apply link leads (one hop), or the link itself; "" for anything not https."""
    if not https_url(link):
        return ""

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        opener.open(urllib.request.Request(link, headers={"User-Agent": USER_AGENT}), timeout=TIMEOUT)
        return link
    except urllib.error.HTTPError as error:
        target = error.headers.get("Location", "") if 300 <= error.code < 400 else ""
        if target.startswith(("mailto:", "tg:")):
            return target
        return https_url(urllib.parse.urljoin(link, target)) if target else link
    except OSError:
        return link


def not_a_form(link: str) -> str:
    """Why this apply link is not a form the bot fills, or ""."""
    if link.startswith(("mailto:", "tg:")):
        return f"applies through {link.split(':', 1)[0]}"
    host = urllib.parse.urlsplit(link).hostname or ""
    return f"applies through {host}" if NOT_A_FORM.search(host) else ""


def apply_with_form(store: Store, session, api_key: str, facts: dict, row: dict, start_url: str, *,
                    ready_status: str, dry_run: bool) -> str:
    """Open the start page and let the filler send the form: its result, or why it stopped."""
    url = row["url"]

    def before_submit():
        # Logged before the final click: a crash after it never sends this application again.
        if not store.move(url, ready_status, "unconfirmed", "pressed the final button"):
            raise filler.FillStopped("the vacancy was taken by another run")

    def give_up(reason: str) -> None:
        if store.status(url) == ready_status:
            store.move(url, ready_status, "failed", reason[:300])

    session.navigate(start_url)
    time.sleep(jobs.PAUSE_RANGE[0] / 2)
    vacancy = {"title": row["title"], "company": row["company"], "letter": row["letter"]}
    try:
        result = filler.run(session, api_key, facts, vacancy, str(jobs.RESUME_FILE), dry_run=dry_run,
                            before_submit=before_submit, log=jobs.log)
    except filler.FillStopped as error:
        give_up(str(error))
        return f"stopped: {error}"
    except content.LLMError as error:
        # A model outage says nothing about the form: the vacancy stays in the queue.
        jobs.log(f"the model did not answer while filling {url}: {error}")
        return "model error"
    except (cdp.BrowserError, OSError) as error:
        give_up(f"browser: {error}")
        raise
    if result == "submitted":
        store.move(url, "unconfirmed", "sent", "confirmed by the page")
    elif result == "unconfirmed":
        store.move(url, "unconfirmed", "unconfirmed", "the page did not confirm the application")
    return result


def judge_and_record(store: Store, api_key: str, facts: dict, site: str, page: dict, ready_status: str,
                     apply_link: str = "") -> None:
    try:
        verdict = match.judge(api_key, facts["profile"], facts["resume"], page, facts["answers"])
    except (content.LLMError, OSError) as error:
        jobs.log(f"could not judge {page['url']}: {error}")
        return
    fit = match.is_fit(verdict)
    status = ready_status if fit else "unfit"
    reason = apply_link if fit and apply_link else f"fit {verdict['fit']}, remote {verdict['remote']}: {verdict['reason']}"
    store.record(page["url"], site, page["company"], page["title"], status, reason, verdict["letter"])
    jobs.log(f"{status}: {page['company']} | {page['title']} ({verdict['fit']}, {verdict['reason'][:120]})")


def next_ready(store: Store, sites: tuple[str, ...], status: str) -> dict | None:
    for site in sites:
        for row in store.ready(site, status):
            reason = jobs.skip_reason(store, row["company"], row["title"])
            if not reason:
                return row
            store.move(row["url"], status, reason)
    return None


def send_one(store: Store, api_key: str, facts: dict, candidate: dict, *, ready_status: str, start_url: str,
             sites: tuple[str, ...], daily_limit: int, dry_run: bool) -> int:
    url = candidate["url"]
    with browser_lock(), jobs.Tab() as session:
        if store.status(url) != ready_status:
            jobs.log("the vacancy was taken by another run; nothing sent")
            return 0
        reason = jobs.skip_reason(store, candidate["company"], candidate["title"])
        if reason:
            store.move(url, ready_status, reason)
            jobs.log(f"the company is now {reason}; nothing sent")
            return 0
        if store.sent_since_any(sites, jobs.day_start()) >= daily_limit:
            jobs.log("daily limit reached while waiting for the browser; nothing sent")
            return 0
        result = apply_with_form(store, session, api_key, facts, candidate, start_url,
                                 ready_status=ready_status, dry_run=dry_run)
    jobs.log(f"{result}: {candidate['company']} | {candidate['title']}")
    return 0


def run_dou_external(store: Store, api_key: str, args) -> int:
    """Called by the DOU job when no vacancy with DOU's own form is waiting: one outgoing link at most."""
    facts = load_facts()
    if facts is None:
        return 1
    candidate = next_ready(store, (dou.SITE,), READY_EXTERNAL)
    if candidate is None:
        rows = [row for row in store.rows(dou.SITE, EXTERNAL, limit=MAX_JUDGE * 3)
                if not jobs.skip_reason(store, row["company"], row["title"])][:MAX_JUDGE]
        pages = []
        if rows:
            with browser_lock(), jobs.Tab() as session:
                for row in rows:
                    page = dou.read_vacancy(session, row["url"])
                    pages.append((row, page))
                    jobs.pause()
        for row, page in pages:
            if page.get("state") == "applied":
                store.move(row["url"], EXTERNAL, "already")
                continue
            link = resolve(page.get("external") or row["reason"])
            why = not_a_form(link) if link else "no apply link"
            if why:
                store.move(row["url"], EXTERNAL, "no_form", why)
                continue
            page = {**page, "company": page.get("company") or row["company"], "title": page.get("title") or row["title"]}
            judge_and_record(store, api_key, facts, dou.SITE, page, READY_EXTERNAL, link)
        candidate = next_ready(store, (dou.SITE,), READY_EXTERNAL)
    if candidate is None:
        jobs.log("no vacancy fits this run")
        return 0
    return send_one(store, api_key, facts, candidate, ready_status=READY_EXTERNAL, start_url=candidate["reason"],
                    sites=(dou.SITE,), daily_limit=args.daily_limit, dry_run=args.dry_run)
