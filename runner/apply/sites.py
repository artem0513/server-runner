"""Applications on a company's own site, for DOU vacancies whose Apply button links out.

The browser opens the apply link and the form filler (runner/apply/filler.py) fills and sends the
form, with the model choosing each step and the code checking it. The vacancy is logged as
"unconfirmed" right before every final click, so a crash after it never leads to a second
application; it goes back to the queue only when the click did not happen or the site showed the
form again with its errors.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request

from runner.apply import filler, jobs, match
from runner.apply.store import EXTERNAL, NEEDS_OWNER, READY_EXTERNAL, Store
from runner.browser import cdp, dou
from runner.browser.lock import browser_lock
from runner.poster import content

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) server-runner job search"
TIMEOUT = 30
# New vacancies the model judges per run.
MAX_JUDGE = 4
# What apply_with_form returns when DeepSeek did not answer: the vacancy waits for the next run.
MODEL_UNAVAILABLE = "model unavailable"
# The owner's contact details, read from LinkedIn's Contact info ({"text": [...lines], "mail": [...]}).
CONTACTS_FILE = jobs.DATA_DIR / "contacts.json"


def load_facts() -> dict | None:
    """CV, profile, the owner's answers and contact details; None when one of the needed ones is missing."""
    resume = match.resume_text(jobs.RESUME_FILE)
    try:
        profile = jobs.PROFILE_FILE.read_text(encoding="utf-8")
    except OSError:
        profile = ""
    answers = jobs.read_answers()
    try:
        saved = json.loads(CONTACTS_FILE.read_text(encoding="utf-8"))
        contacts = "\n".join([str(line) for line in saved.get("text", [])] + list(saved.get("mail", [])))
    except (OSError, ValueError, AttributeError, TypeError):
        contacts = ""
    if not resume or not profile or not match.EMAIL.search(contacts):
        # Without an address of the owner's every contact field would be refused and the vacancy burned.
        return None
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
    """Where a redirecting apply link leads (one hop), or the link itself; "" for anything not https.

    Only the first hop is followed here; every page the form then shows is checked again by the filler.
    """
    if not https_url(link):
        return ""

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(urllib.request.Request(link, headers={"User-Agent": USER_AGENT}), timeout=TIMEOUT):
            return link
    except urllib.error.HTTPError as error:
        with error:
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
    return f"applies through {host}" if filler.blocked_host(host) else ""


def apply_with_form(store: Store, session, api_key: str, facts: dict, row: dict, start_url: str, *,
                    ready_status: str, dry_run: bool) -> str:
    """Open the start page and let the filler send the form: its result, or why it stopped."""
    url = row["url"]

    def before_submit():
        # Logged before the final click: a crash after it never sends this application again.
        if not store.move(url, ready_status, "unconfirmed", "pressed the final button"):
            raise filler.FillStopped("the vacancy was taken by another run")

    def undo_submit():
        # The click did not land, or the site showed the form again with its errors: nothing was taken.
        store.move(url, "unconfirmed", ready_status, start_url)

    def give_up(reason: str) -> None:
        # A dry run leaves the vacancy for the real one.
        if not dry_run and store.status(url) == ready_status:
            store.move(url, ready_status, "failed", reason[:300])

    vacancy = {"title": row["title"], "company": row["company"], "letter": row["letter"],
               "location": row.get("location", "")}
    try:
        session.navigate(start_url)
        time.sleep(dou.PAGE_WAIT_SECONDS)
        result = filler.run(session, api_key, facts, vacancy, str(jobs.RESUME_FILE), dry_run=dry_run,
                            before_submit=before_submit, undo_submit=undo_submit, log=jobs.log)
    except filler.NeedsOwner as error:
        store.move(url, "unconfirmed", NEEDS_OWNER, str(error))
        return f"needs the owner: {error}"
    except filler.FillStopped as error:
        give_up(str(error))
        return f"stopped: {error}"
    except content.APIError as error:
        # DeepSeek is down or unreachable: that says nothing about the form, so the vacancy waits.
        jobs.log(f"the model did not answer while filling {url}: {error}")
        return MODEL_UNAVAILABLE
    except content.LLMError as error:
        give_up(f"the model gave no usable step: {error}")
        return f"stopped: {error}"
    except (cdp.BrowserError, OSError) as error:
        give_up(f"browser: {error}")
        raise
    if result == "submitted":
        # Usually after the final click; a page that said so without one still means it was sent.
        if not store.move(url, "unconfirmed", "sent", "confirmed by the page"):
            store.move(url, ready_status, "sent", "the page said the application was received")
    return result


def judge_and_record(store: Store, api_key: str, facts: dict, page: dict, apply_link: str) -> None:
    try:
        verdict = match.judge(api_key, facts["profile"], facts["resume"], page, facts["answers"])
    except (content.LLMError, OSError) as error:
        jobs.log(f"could not judge {page['url']}: {error}")
        return
    if match.is_fit(verdict):
        store.record(page["url"], dou.SITE, page["company"], page["title"], READY_EXTERNAL, apply_link,
                     verdict["letter"], priority=verdict["priority"])
    else:
        store.record(page["url"], dou.SITE, page["company"], page["title"], "unfit",
                     f"fit {verdict['fit']}, remote {verdict['remote']}: {verdict['reason']}")
    jobs.log(f"{'ready' if match.is_fit(verdict) else 'unfit'}: {page['company']} | {page['title']} "
             f"({verdict['fit']}, {verdict['reason'][:120]}; priority {verdict['priority']})")


def next_ready(store: Store, site: str = dou.SITE, wait=lambda row: False) -> dict | None:
    """The first vacancy to send; one that `wait` holds back stays in the queue."""
    for row in store.ready(site, READY_EXTERNAL):
        if wait(row):
            continue
        reason = jobs.skip_reason(store, row["company"], row["title"], site)
        if not reason:
            return row
        store.move(row["url"], READY_EXTERNAL, reason)
    return None


def waiting_external(store: Store) -> list[dict]:
    """Up to MAX_JUDGE outgoing vacancies to judge; those of excluded companies leave the queue."""
    chosen = []
    for row in store.rows(dou.SITE, EXTERNAL):
        reason = jobs.skip_reason(store, row["company"], row["title"])
        if reason:
            store.move(row["url"], EXTERNAL, reason)
            continue
        chosen.append(row)
        if len(chosen) >= MAX_JUDGE:
            break
    return chosen


def judge_waiting_external(store: Store, api_key: str, facts: dict) -> None:
    """Read and judge up to MAX_JUDGE DOU vacancies whose Apply links out; each leaves the "external" queue."""
    rows = waiting_external(store)
    if not rows:
        return
    pages = []
    with browser_lock(), jobs.Tab() as session:
        for row in rows:
            pages.append((row, dou.read_vacancy(session, row["url"])))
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
        judge_and_record(store, api_key, facts, page, link)


def send_external(store: Store, api_key: str, facts: dict, candidate: dict, args, site: str = dou.SITE) -> str:
    """Apply on the company's site for one judged vacancy, under the browser lock; what came of it."""
    url = candidate["url"]
    with browser_lock(), jobs.Tab() as session:
        if store.status(url) != READY_EXTERNAL:
            jobs.log("the vacancy was taken by another run; nothing sent")
            return "taken"
        reason = jobs.skip_reason(store, candidate["company"], candidate["title"], site)
        if reason:
            store.move(url, READY_EXTERNAL, reason)
            jobs.log(f"the company is now {reason}; nothing sent")
            return reason
        if store.sent_since(site, jobs.day_start()) >= args.daily_limit:
            jobs.log("daily limit reached while waiting for the browser; nothing sent")
            return "daily limit"
        result = apply_with_form(store, session, api_key, facts, candidate, candidate["reason"],
                                 ready_status=READY_EXTERNAL, dry_run=args.dry_run)
    jobs.log(f"{result}: {candidate['company']} | {candidate['title']}")
    return result
