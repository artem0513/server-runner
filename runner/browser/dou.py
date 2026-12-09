"""DOU job board pages: read the vacancy lists and vacancies, and send the site's own application form."""

import re
import time
import urllib.parse

from runner.browser.cdp import BrowserError

SITE = "dou"
HOST = "jobs.dou.ua"
VACANCY_PATH = re.compile(r"^/companies/[^/]+/vacancies/\d+/?$")
PAGE_WAIT_SECONDS = 4
FORM_WAIT_SECONDS = 15
SENT_WAIT_SECONDS = 30
# Words of a challenge page; the job stops there and never tries to pass it. Only the title and the
# top of the page are read, so a vacancy that mentions a captcha in its text is not mistaken for one.
CHALLENGE = re.compile(r"captcha|humans only|just a moment|verify you are human|unusual traffic|"
                       r"attention required", re.IGNORECASE)
CHALLENGE_TEXT_CHARS = 600
# A challenge widget shown over the page: a reCAPTCHA puzzle frame or a Cloudflare check. These frames
# are often loaded hidden or off-screen in advance, so only a visible one with a size on screen counts.
CHALLENGE_FRAME = ("iframe[src*='recaptcha'][src*='bframe'], iframe[src*='challenges.cloudflare.com'], "
                   "iframe[src*='hcaptcha.com']")


class DouError(BrowserError):
    """The page is not in a state the job can act on."""


class DouChallenge(DouError):
    """The site asked to prove a human is there: the job stops for the day."""


def search_url(keyword: str) -> str:
    """The DOU vacancy list for a keyword search."""
    return f"https://{HOST}/vacancies/?search={urllib.parse.quote_plus(keyword)}"


def list_url(search: str) -> str:
    """A vacancy list to read from one line of the owner's searches: an address as given (https:// added
    when it was left out), otherwise a keyword search."""
    if "://" in search:
        return search
    if search.casefold().startswith(f"{HOST}/"):
        return f"https://{search}"
    return search_url(search)


def vacancy_url(url: str) -> str:
    """The canonical vacancy address, or "" when the link is not a DOU vacancy."""
    try:
        parts = urllib.parse.urlsplit(url or "")
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.hostname != HOST or parts.port is not None or "@" in parts.netloc:
        return ""
    if not VACANCY_PATH.match(parts.path):
        return ""
    return f"https://{HOST}{parts.path.rstrip('/')}/"


_READ_LIST = r"""(() => [...document.querySelectorAll('li.l-vacancy')].map(li => ({
  url: (li.querySelector('a.vt') || {}).href || '',
  title: ((li.querySelector('a.vt') || {}).innerText || '').trim(),
  company: ((li.querySelector('a.company') || {}).innerText || '').trim(),
})))()"""

_COUNT_ITEMS = "document.querySelectorAll('li.l-vacancy').length"
_MORE_BUTTON = "document.querySelector('.more-btn a')"
_MORE_VISIBLE = "!!document.querySelector('.more-btn a')?.offsetParent"
# One press loads the rest of a list today (70 .NET jobs on 2026-12-09); the cap guards
# against a list that keeps offering more.
MORE_PRESSES = 5
MORE_WAIT_SECONDS = 15

_READ_VACANCY = r"""(() => {
  const form = document.querySelector('form[name=reply-form]');
  const external = document.querySelector('a.replied-external');
  const button = document.querySelector('#reply-btn-id');
  let state = 'none';
  if (form && /(^|\s)sent(\s|$)/.test(form.className)) state = 'applied';
  else if (form && button) state = 'form';
  else if (external) state = 'external';
  else if (button) state = 'login';
  return {
    title: ((document.querySelector('.l-vacancy h1') || {}).innerText || '').trim(),
    company: ((document.querySelector('.b-compinfo .l-n a') || {}).innerText || '').trim(),
    text: ((document.querySelector('.l-vacancy') || {}).innerText || '').trim(),
    external: external ? external.href : '',
    state,
  };
})()"""


def check_challenge(session) -> None:
    """Raise DouChallenge when the page shows a human check."""
    found = session.evaluate(
        "(() => { const frame = [...document.querySelectorAll(%r)].some(f => { "
        "const style = getComputedStyle(f); const box = f.getBoundingClientRect(); "
        "return style.visibility !== 'hidden' && style.display !== 'none' && Number(style.opacity) > 0 "
        "&& box.width > 20 && box.height > 20 && box.bottom > 0 && box.right > 0 "
        "&& box.top < innerHeight && box.left < innerWidth; }); "
        "return {frame, text: (document.title || '') + ' ' + "
        "(document.body ? document.body.innerText.slice(0, %d) : '')}; })()"
        % (CHALLENGE_FRAME, CHALLENGE_TEXT_CHARS)) or {}
    if found.get("frame") or CHALLENGE.search(str(found.get("text") or "")):
        raise DouChallenge("DOU showed a human check; the job stops and does not try to pass it")


def _load_all(session) -> None:
    """Press "More jobs" until the list stops growing: a list page shows only its first 20 at first."""
    for _ in range(MORE_PRESSES):
        before = session.evaluate(_COUNT_ITEMS) or 0
        if not session.evaluate(_MORE_VISIBLE) or not session.click(_MORE_BUTTON):
            return
        if not session.wait_for(f"{_COUNT_ITEMS} > {int(before)}", timeout=MORE_WAIT_SECONDS):
            return


def list_vacancies(session, search_url: str) -> list[dict]:
    session.navigate(search_url)
    time.sleep(PAGE_WAIT_SECONDS)
    check_challenge(session)
    _load_all(session)
    found = []
    for item in session.evaluate(_READ_LIST) or []:
        url = vacancy_url(item.get("url", ""))
        if url and item.get("company"):
            found.append({"url": url, "title": item.get("title", ""), "company": item["company"]})
    return found


def read_vacancy(session, url: str) -> dict:
    """The vacancy text and the state of its application: applied, form, external, login or none."""
    if not vacancy_url(url):
        raise DouError(f"not a DOU vacancy: {url}")
    session.navigate(url)
    time.sleep(PAGE_WAIT_SECONDS)
    check_challenge(session)
    page = session.evaluate(_READ_VACANCY) or {}
    page["url"] = url
    return page


def fill_form(session, url: str, letter: str, resume_path: str) -> None:
    """Open the site's form and put the letter and the CV in it; nothing is sent."""
    page = read_vacancy(session, url)
    if page.get("state") != "form":
        raise DouError(f"the vacancy has no open application form (state {page.get('state')})")
    if not session.click("document.querySelector('#reply-btn-id')"):
        check_challenge(session)
        raise DouError("could not open the application form")
    if not session.wait_for("!!document.querySelector('form[name=reply-form] #reply_descr')?.offsetParent",
                            timeout=FORM_WAIT_SECONDS):
        check_challenge(session)
        raise DouError("the application form did not open")
    if not session.click("document.querySelector('#reply_descr')"):
        raise DouError("could not click the cover letter field")
    if not session.evaluate("(() => { const area = document.querySelector('#reply_descr'); area.focus(); "
                            "return document.activeElement === area; })()"):
        raise DouError("could not focus the cover letter field")
    session.insert_text(letter)
    typed = session.evaluate("document.querySelector('#reply_descr').value")
    if (typed or "").strip() != letter.strip():
        raise DouError("the cover letter field does not hold the letter")
    session.set_file_input("form[name=reply-form] input[type=file][name=user_cv]", [resume_path])
    attached = session.evaluate("document.querySelector('form[name=reply-form] input[name=user_cv]').files.length")
    if attached != 1:
        raise DouError("the CV file was not attached")


def cancel_form(session) -> None:
    session.click("document.querySelector('form[name=reply-form] .replied-btn.cancel')")


def _sent(session) -> bool:
    return bool(session.evaluate(
        r"/(^|\s)sent(\s|$)/.test(document.querySelector('form[name=reply-form]')?.className || '')"))


def _wait_sent(session, timeout: float = SENT_WAIT_SECONDS) -> bool:
    if session.wait_for(
            r"/(^|\s)sent(\s|$)/.test(document.querySelector('form[name=reply-form]')?.className || '')",
            timeout=timeout):
        return True
    return _sent(session)


def _wait_for_button(session, timeout: float = 20.0) -> bool:
    """The Send button is sometimes still disabled while the page finishes its own checks."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ready = session.evaluate("""
            (() => {
              const button = document.querySelector('form[name=reply-form] button.replied-btn.send');
              if (!button) return false;
              return !button.disabled && !!button.offsetParent;
            })()
        """)
        if ready:
            return True
        time.sleep(0.5)
    return False


def submit(session) -> bool:
    """Press Send and confirm the page took it. False means the application was not sent.

    A mouse click on this button regularly does nothing: the page keeps the "replied" class and the
    form is never posted. The form's own submit path is then used, and the result is checked again.
    """
    if not _wait_for_button(session):
        check_challenge(session)
        raise DouError("the Send button never became ready")
    if not session.click("document.querySelector('form[name=reply-form] button.replied-btn.send')"):
        check_challenge(session)
        raise DouError("could not press Send")
    if _wait_sent(session):
        return True
    time.sleep(2)
    session.evaluate("""
        (() => {
          const form = document.querySelector('form[name=reply-form]');
          const button = form && form.querySelector('button.replied-btn.send');
          if (!form || !button) return false;
          form.requestSubmit(button);
          return true;
        })()
    """)
    if _wait_sent(session):
        return True
    check_challenge(session)
    return False


