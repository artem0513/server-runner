"""Apply to vacancies, one application per run.

  server_runner.py apply dou [--dry-run]      watch DOU through the owner's logged-in account: judge new
                                              vacancies every run, send the one judged first, on DOU's own
                                              form or on the company's site
  server_runner.py apply status               show the latest vacancies and what happened to them
"""

import argparse
import os
import random
import sys
import time
import zoneinfo
from datetime import datetime
from pathlib import Path

from runner.apply import match
from runner.apply.store import APPLIED, READY, Store, queue_order, role_key
from runner.browser import cdp, dou, tidy_tabs
from runner.browser.lock import browser_lock
from runner.poster import content
from runner.scout.candidates import is_excluded_company

CONFIG_DIR = Path(os.environ.get("SERVER_RUNNER_CONFIG", "/etc/server-runner"))
DATA_DIR = Path(os.environ.get("SERVER_RUNNER_APPLY_DATA", "/var/lib/server-runner/apply"))
PROFILE_FILE = Path(os.environ.get("SERVER_RUNNER_PROFILE", "/var/lib/server-runner/scout/profile.local.md"))
KEY_FILE = CONFIG_DIR / "deepseek-api-key"
# The CV the browser attaches: the browser runs as another user, so the file is world-readable
# inside a folder others may only traverse (see README).
RESUME_FILE = DATA_DIR / "resume.pdf"
DB_FILE = DATA_DIR / "applications.sqlite3"
# DOU searches, one keyword or list address per line (deploy/job-search-questions.sh writes it); the
# built-ins follow the original owner's profile.
SEARCHES_FILE = CONFIG_DIR / "apply" / "dou-searches.txt"
# The owner's answers for application forms (where he may work, formats, salary, notice).
ANSWERS_FILE = CONFIG_DIR / "apply" / "answers.md"
# Every location and format: which ones fit is the owner's call in /etc/server-runner/apply/answers.md.
DOU_SEARCHES = (
    "https://jobs.dou.ua/vacancies/?category=.NET",
    "https://jobs.dou.ua/vacancies/?search=LLM",
    "https://jobs.dou.ua/vacancies/?search=RAG",
    "https://jobs.dou.ua/vacancies/?search=Azure+.NET",
)
# Applications per site and Kyiv calendar day; the timer runs every half hour, so they spread over the day.
DAILY_LIMIT = 12
# New vacancies opened per run, so a run reads a handful of pages like a person would.
MAX_OPEN = 4
# Pause between two page loads, in seconds.
PAUSE_RANGE = (8, 25)
# The site of the applications sent straight to companies (runner/apply/companies.py).
COMPANIES_SITE = "companies"
# After a human check the job stays away from the site for this long.
CHALLENGE_PAUSE_HOURS = 24
# The calendar day of the daily limit; the server has the zone database, a bare test machine may not.
LOCAL_ZONE_NAME = "Europe/Kyiv"
# Pages shown while Cloudflare verifies the browser; a title like this means a human must press the box.
CHALLENGE_TITLES = ("just a moment", "verifying you are human", "performing security verification")
SOLVE_PAGE = "https://jobs.dou.ua/"
SOLVE_WAIT_SECONDS = (0.5, 0.5)


def local_zone():
    try:
        return zoneinfo.ZoneInfo(LOCAL_ZONE_NAME)
    except zoneinfo.ZoneInfoNotFoundError:
        return datetime.now().astimezone().tzinfo


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def key_file() -> Path | None:
    credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if credential_dir:
        candidate = Path(credential_dir) / "deepseek-api-key"
        if candidate.exists():
            return candidate
    return KEY_FILE if KEY_FILE.exists() else None


def day_start(now: float | None = None) -> float:
    moment = datetime.fromtimestamp(time.time() if now is None else now, local_zone())
    return moment.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def searches() -> list[str]:
    try:
        lines = SEARCHES_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return list(DOU_SEARCHES)
    chosen = [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]
    return [dou.list_url(line) for line in chosen] or list(DOU_SEARCHES)


def challenge_stamp(site: str) -> Path:
    return DATA_DIR / f"challenge-{site}.stamp"


def paused_by_challenge(site: str, now: float | None = None) -> bool:
    try:
        stamp = challenge_stamp(site).stat().st_mtime
    except OSError:
        return False
    return (time.time() if now is None else now) - stamp < CHALLENGE_PAUSE_HOURS * 3600


def pause() -> None:
    time.sleep(random.uniform(*PAUSE_RANGE))


class Tab:
    """A tab of its own in the shared browser, closed when the block ends."""

    def __enter__(self):
        self.base = cdp.attach()
        self.target = self.session = None
        try:
            self.target = self.base.call("Target.createTarget", {"url": "about:blank"})["targetId"]
            page = next((item for item in cdp.page_targets() if item.get("id") == self.target), None)
            if page is None:
                raise cdp.BrowserError("the new tab did not appear")
            self.session = cdp.Session(page["webSocketDebuggerUrl"])
            # A background tab gets no keyboard focus, so typed text would go nowhere.
            self.session.call("Page.bringToFront")
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self.session

    def __exit__(self, *exc):
        try:
            if self.session is not None:
                self.session.close()
        finally:
            try:
                if self.target is not None:
                    self.base.call("Target.closeTarget", {"targetId": self.target})
            except (cdp.BrowserError, OSError) as error:
                # The tab is already gone (closed by the browser or a tidy-up): the work in it is saved.
                log(f"the job's tab could not be closed: {error}")
            finally:
                self.base.close()
        return False


def skip_reason(store: Store, company: str, title: str, site: str = dou.SITE) -> str:
    # A company that already got an application may get another one for a different vacancy (the
    # owner's choice); each vacancy address is applied to once, as every known address is skipped.
    if is_excluded_company(f"{company} {title}"):
        return "excluded"
    # The same role reached through DOU and through the company's own site gets one application.
    if title and any(site == COMPANIES_SITE or row["site"] == COMPANIES_SITE for row in store.with_status(APPLIED)
                     if role_key(row["company"], row["title"]) == role_key(company, title)):
        return "duplicate"
    return ""


def discover(store: Store, session) -> list[dict]:
    """Open up to MAX_OPEN new vacancies; log every one; return those with an open form."""
    fresh, seen = [], set()
    for search in searches():
        for item in dou.list_vacancies(session, search):
            if len(fresh) >= MAX_OPEN:
                break
            if item["url"] in seen or store.known(item["url"]):
                continue
            seen.add(item["url"])
            reason = skip_reason(store, item["company"], item["title"])
            if reason:
                store.record(item["url"], dou.SITE, item["company"], item["title"], reason)
            else:
                fresh.append(item)
        pause()
        if len(fresh) >= MAX_OPEN:
            break
    open_forms = []
    for item in fresh:
        page = dou.read_vacancy(session, item["url"])
        company = page.get("company") or item["company"]
        title = page.get("title") or item["title"]
        state = page.get("state")
        if state == "login":
            raise dou.DouError("DOU shows the apply button without the form: log in to DOU in the browser")
        if state == "applied":
            store.record(item["url"], dou.SITE, company, title, "already")
        elif state == "external":
            store.record(item["url"], dou.SITE, company, title, "external", page.get("external", ""))
        elif state == "form":
            open_forms.append({**page, "company": company, "title": title})
        else:
            store.record(item["url"], dou.SITE, company, title, "no_form")
        pause()
    return open_forms


def read_answers() -> str:
    """The owner's answers for application forms: they decide location, format, salary and notice."""
    try:
        return ANSWERS_FILE.read_text(encoding="utf-8")
    except OSError:
        return ""


def judge_all(store: Store, api_key: str, profile: str, resume: str, pages: list[dict], answers: str = "") -> None:
    for page in pages:
        try:
            verdict = match.judge(api_key, profile, resume, page, answers)
        except (content.LLMError, OSError) as error:
            # requests' errors are OSErrors; the vacancy stays unknown and is read again next run.
            log(f"could not judge {page['url']}: {error}")
            continue
        status = READY if match.is_fit(verdict) else "unfit"
        reason = f"fit {verdict['fit']}, remote {verdict['remote']}: {verdict['reason']}"
        store.record(page["url"], dou.SITE, page["company"], page["title"], status, reason, verdict["letter"],
                     priority=verdict["priority"])
        log(f"{status}: {page['company']} | {page['title']} ({reason}; priority {verdict['priority']})")


def next_ready(store: Store) -> dict | None:
    for item in store.ready(dou.SITE):
        reason = skip_reason(store, item["company"], item["title"])
        if not reason:
            return item
        store.move(item["url"], READY, reason)
    return None


def _page_titles() -> list[str]:
    """Read the browser's page titles without attaching a debugger to the page."""
    import json
    import urllib.request

    try:
        with urllib.request.urlopen("http://127.0.0.1:9222/json/list", timeout=10) as response:
            targets = json.load(response)
    except OSError:
        return []
    return [str(target.get("title") or "") for target in targets if target.get("type") == "page"]


def _challenge_shown(titles: list[str]) -> bool:
    return any(any(marker in title.casefold() for marker in CHALLENGE_TITLES) for title in titles)


def solve(args) -> int:
    """Open DOU in a tab that stays open, and wait until a human passes Cloudflare's check in noVNC.

    The tab is created for this check only and closed once the site opens. The browser is left
    alone while the check runs: no debugger stays attached to the page.
    """
    import time

    def close_dou_tab() -> None:
        try:
            base = cdp.attach()
        except cdp.BrowserError:
            return
        try:
            for item in cdp.page_targets():
                if "dou.ua" in (item.get("url") or ""):
                    base.call("Target.closeTarget", {"targetId": item["id"]})
        except (cdp.BrowserError, OSError):
            pass
        finally:
            base.close()

    try:
        with browser_lock():
            tidy_tabs.main([])
            base = cdp.attach()
            target = base.call("Target.createTarget", {"url": "about:blank"})["targetId"]
            page = next((item for item in cdp.page_targets() if item.get("id") == target), None)
            if page is None:
                raise cdp.BrowserError("the tab did not appear")
            session = cdp.Session(page["webSocketDebuggerUrl"])
            try:
                session.call("Page.enable")
                session.call("Page.bringToFront")
                session.navigate(SOLVE_PAGE)
            finally:
                session.close()
                base.close()
    except (cdp.BrowserError, OSError) as error:
        log(f"cannot open the browser: {error}")
        log("run: systemctl start scout-browser-login.service  (keeps the desktop up for an hour)")
        return 1

    print("Open the server desktop in noVNC, press 'Verify you are human', then come back.")
    print("  ssh -L 6080:127.0.0.1:6080 root@<server>  ->  http://localhost:6080/vnc.html")
    print("  or the published URL: https://vnc.184.174.38.244.nip.io/vnc.html")
    print("The tab stays open without a debugger attached while the check runs.", flush=True)

    minutes = float(getattr(args, "minutes", 15) or 0)
    if minutes <= 0:
        return 0

    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        titles = _page_titles()
        if titles and not _challenge_shown(titles):
            try:
                base = cdp.attach()
                dou_page = next((item for item in cdp.page_targets()
                                 if "dou.ua" in (item.get("url") or "")), None)
                if dou_page is not None:
                    session = cdp.Session(dou_page["webSocketDebuggerUrl"])
                    session.call("Runtime.enable")
                    title = str(session.evaluate("document.title") or "")
                    session.close()
                    base.close()
                    # A real DOU page carries DOU in its title; a page mid-reload or a New Tab does not.
                    if "dou" in title.casefold() and not any(
                            marker in title.casefold() for marker in CHALLENGE_TITLES):
                        try:
                            challenge_stamp(dou.SITE).unlink()
                        except OSError:
                            pass
                        close_dou_tab()
                        print(f"passed: the site opened ({title[:60]}); the next run will continue normally")
                        return 0
                else:
                    base.close()
            except (cdp.BrowserError, OSError):
                pass
        time.sleep(2)

    print("the check did not pass in time; the DOU tab stays open and the job keeps its pause")
    return 1

def run_dou(args) -> int:
    """Watch DOU every run: read and judge new vacancies, even once the day's applications are out;
    then, within the daily limit, send the one judged vacancy that has waited longest."""
    from runner.apply import sites
    store = Store(DB_FILE)
    if paused_by_challenge(dou.SITE):
        log("DOU asked for a human check less than a day ago; skipping this run. "
            "To pass it once: open the server desktop (noVNC), press the box, or run: "
            "server_runner.py apply solve --minutes 15")
        return 0
    if not os.access(RESUME_FILE, os.R_OK):
        log(f"the CV is missing: put it at {RESUME_FILE} (see README)")
        return 1
    resume = match.resume_text(RESUME_FILE)
    try:
        profile = PROFILE_FILE.read_text(encoding="utf-8")
    except OSError:
        profile = ""
    if not resume or not profile:
        log("the CV text or the profile could not be read; nothing is judged without them")
        return 1
    api_key = content.read_api_key(key_file())
    try:
        with browser_lock(), Tab() as session:
            pages = discover(store, session)
        judge_all(store, api_key, profile, resume, pages, read_answers())
        facts = sites.load_facts()
        if facts is None:
            log(f"the owner's e-mail in {sites.CONTACTS_FILE} is missing: no application on a company's site")
        else:
            sites.judge_waiting_external(store, api_key, facts)
        sent_today = store.sent_since(dou.SITE, day_start())
        if sent_today >= args.daily_limit:
            log(f"daily limit reached: {sent_today} of {args.daily_limit} applications today; vacancies were judged")
            return 0
        waiting = [row for row in (next_ready(store), sites.next_ready(store) if facts else None) if row]
        if not waiting:
            log("no vacancy fits this run")
            return 0
        # The owner's priority first, then the vacancy judged first, on DOU or on the company's site.
        waiting.sort(key=queue_order)
        candidate = waiting[0]
        if candidate["status"] != READY:
            if sites.send_external(store, api_key, facts, candidate, args) != sites.MODEL_UNAVAILABLE:
                return 0
            # The model is down: a vacancy with DOU's own form needs no model to be sent, so it goes instead.
            candidate = next((row for row in waiting if row["status"] == READY), None)
            if candidate is None:
                return 0
        url = candidate["url"]
        with browser_lock(), Tab() as session:
            # Another run may have taken this vacancy or filled the day while this one waited for the lock.
            if store.status(url) != READY:
                log("the vacancy was taken by another run; nothing sent")
                return 0
            reason = skip_reason(store, candidate["company"], candidate["title"])
            if reason:
                store.move(url, READY, reason)
                log(f"the company is now {reason}; nothing sent")
                return 0
            if store.sent_since(dou.SITE, day_start()) >= args.daily_limit:
                log("daily limit reached while waiting for the browser; nothing sent")
                return 0
            try:
                dou.fill_form(session, url, candidate["letter"], str(RESUME_FILE))
            except dou.DouChallenge:
                raise
            except (cdp.BrowserError, OSError) as error:
                # Nothing was sent: the vacancy leaves the queue so the next run takes another one.
                store.move(url, READY, "failed", str(error))
                raise dou.DouError(str(error)) from error
            if args.dry_run:
                dou.cancel_form(session)
                log(f"dry run, nothing sent: {candidate['company']} | {candidate['title']}\n{candidate['letter']}")
                return 0
            # Logged before Send, so a crash after the click can never lead to a second application.
            if not store.move(url, READY, "unconfirmed", "pressed Send"):
                log("the vacancy was taken by another run; nothing sent")
                return 0
            confirmed = dou.submit(session)
        if not confirmed:
            # The page may not show the class but still have taken the form: ask the vacancy itself.
            with browser_lock(), Tab() as session:
                page_state = dou.read_vacancy(session, url).get("state")
            if page_state == "applied":
                confirmed = True
        if confirmed:
            store.move(url, "unconfirmed", "sent")
            log(f"sent: {candidate['company']} | {candidate['title']}")
        else:
            store.move(url, "unconfirmed", "unconfirmed", "the page did not confirm the application")
            log(f"NOT SENT, the form did not go through and is not repeated: "
                f"{candidate['company']} | {candidate['title']}")
        return 0
    except dou.DouChallenge as error:
        challenge_stamp(dou.SITE).touch()
        log(str(error))
        return 1
    except dou.DouError as error:
        log(f"DOU: {error}")
        return 1


def run_companies(args) -> int:
    from runner.apply import companies
    return companies.run(args)


def status(args) -> int:
    from runner.apply import companies
    store = Store(DB_FILE)
    print(f"sent today on DOU: {store.sent_since(dou.SITE, day_start())}, "
          f"to companies: {store.sent_since(companies.SITE, day_start())}")
    for row in store.latest(args.limit, args.status):
        stamp = datetime.fromtimestamp(row["updated_ts"], local_zone()).strftime("%Y-%m-%d %H:%M")
        print(f"{stamp}  {row['status']:<11} {row['company']} | {row['title']}\n"
              f"    {row['url']}  {row['reason']}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="server_runner.py apply", description="Job applications")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("dou", help="Find, judge and send at most one DOU application")
    run.add_argument("--dry-run", action="store_true",
                     help="fill the form, then cancel (DOU) or stop before the final button (company site)")
    run.add_argument("--daily-limit", type=int, default=DAILY_LIMIT)
    run.set_defaults(func=run_dou)
    direct = commands.add_parser("companies", help="Send the CV to one company of the list, in the order of company-search.txt")
    direct.add_argument("--dry-run", action="store_true", help="fill the form, then stop before the final button")
    direct.add_argument("--daily-limit", type=int, help="instead of the one in company-search.txt")
    direct.set_defaults(func=run_companies)
    solve_cmd = commands.add_parser("solve", help="Open DOU for the human check and wait for it to pass")
    solve_cmd.add_argument("--minutes", type=float, default=15,
                           help="how long to wait for the check; 0 only opens the page")
    solve_cmd.set_defaults(func=solve)
    show = commands.add_parser("status", help="Show the latest vacancies and their outcome")
    show.add_argument("--limit", type=int, default=30)
    show.add_argument("--status", help="only this status, e.g. external, sent, ready")
    show.set_defaults(func=status)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
