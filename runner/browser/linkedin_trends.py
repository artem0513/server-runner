"""Find popular posts in the feed and post search, and repost a post with the account's own text.

Reading never clicks anything that changes the account: it scrolls, expands truncated texts and
takes each post's link from its menu's copy-link item. Every selector and label comes from
linkedin_page.
"""

import hashlib
import json
import re
import time
from urllib.parse import quote

from runner.browser import cdp
from runner.browser import linkedin_engage as engage
from runner.browser import linkedin_page as page
from runner.browser import linkedin_ui

PAGE_SETTLE_SECONDS = 7.0
SCROLL_PIXELS = 1400
SCROLL_PAUSE_SECONDS = 2.5
# Feed and search pages keep only the posts near the screen, so each one is read while visible.
SCROLLS_PER_PAGE = 12
ITEM_TEXT_LIMIT = 3000
# How long the repost menu and composer may take to appear, and the post to be confirmed.
REPOST_STEP_SECONDS = 15.0
REPOST_CONFIRM_SECONDS = 40

_COUNT = re.compile(r"^(\d+(?:[.,]\d+)*)\s*([KkMm]?)$")

_READ_ITEMS = """(() => {
  const C = %s;
  const short = (s, n) => (s || '').replace(/\\s+/g, ' ').trim().slice(0, n);
  const items = Array.from(document.querySelectorAll(C.FEED_ITEM));
  // Expanding a truncated text changes only this page.
  items.forEach(item => Array.from(item.querySelectorAll('button'))
    .filter(b => (b.innerText || '').trim() === C.SEE_MORE_TEXT).forEach(b => b.click()));
  return items.map(item => {
    const buttons = Array.from(item.querySelectorAll('button'));
    const menu = buttons.find(b => (b.getAttribute('aria-label') || '').startsWith(C.POST_AUTHOR_PREFIX));
    const counter = (test) => {
      const button = buttons.find(b => test(b.getAttribute('aria-label') || ''));
      return button ? (button.innerText || '').trim() : '';
    };
    const links = Array.from(item.querySelectorAll('a')).map(a => a.href || '');
    return {
      author: menu ? menu.getAttribute('aria-label').slice(C.POST_AUTHOR_PREFIX.length) : '',
      text: short(item.innerText, %d),
      promoted: (item.innerText || '').includes(C.PROMOTED_TEXT),
      reactions: counter(label => label.startsWith(C.REACTION_BUTTON_PREFIX)),
      comments: counter(label => label === C.COMMENT_LABEL),
      reposts: counter(label => label === C.REPOST_LABEL),
      video: !!item.querySelector('video'),
      image: !!Array.from(item.querySelectorAll('img')).find(img => img.alt === C.POST_IMAGE_ALT),
      group: links.some(href => href.includes(encodeURIComponent(C.GROUP_POST_MARK)) || href.includes(C.GROUP_POST_MARK)),
    };
  }).filter(item => item.author);
})()"""

_CONSTANTS = json.dumps({name: getattr(page, name) for name in (
    "FEED_ITEM", "POST_AUTHOR_PREFIX", "PROMOTED_TEXT", "REACTION_BUTTON_PREFIX", "COMMENT_LABEL",
    "REPOST_LABEL", "SEE_MORE_TEXT", "POST_IMAGE_ALT", "GROUP_POST_MARK")})


class TrendError(RuntimeError):
    pass


def parse_count(text: str) -> int:
    """A counter as shown under a post: "1,252", "2.1K", "3M"; empty or zero-width is 0."""
    cleaned = (text or "").replace("​", "").replace("\xa0", " ").strip()
    match = _COUNT.match(cleaned)
    if not match:
        return 0
    number, suffix = match.groups()
    if suffix:
        value = float(number.replace(",", "."))
        return int(value * (1000 if suffix in "Kk" else 1_000_000))
    return int(number.replace(",", "").replace(".", ""))


def item_key(author: str, text: str) -> str:
    """A stable key of a post seen in a list: its author and the start of its text."""
    head = engage.head_of(text)
    return "trend:" + hashlib.sha1(f"{author}\n{head}".encode("utf-8")).hexdigest()[:16]


def media_of(item: dict) -> str:
    return "video" if item.get("video") else "image" if item.get("image") else "text"


def source_urls(queries: list[str], include_feed: bool = True) -> list[str]:
    urls = [page.FEED_URL] if include_feed else []
    urls.extend(page.CONTENT_SEARCH_URL.format(keywords=quote(query)) for query in queries)
    return urls


def popular(item: dict, min_reactions: int, min_comments: int) -> bool:
    return item["reactions"] >= min_reactions or item["comments"] >= min_comments


def collect(session: cdp.Session, urls: list[str], *, min_reactions: int, min_comments: int,
            known: set[str], limit: int, log=lambda message: None) -> list[dict]:
    """Popular posts on these pages, each with its link; posts whose key is in `known` are skipped."""
    found: list[dict] = []
    seen = set(known)
    for url in urls:
        if len(found) >= limit:
            break
        session.navigate(url)
        time.sleep(PAGE_SETTLE_SECONDS)
        for _ in range(SCROLLS_PER_PAGE):
            for raw in session.evaluate(_READ_ITEMS % (_CONSTANTS, ITEM_TEXT_LIMIT)) or []:
                if raw.get("promoted"):
                    continue
                item = dict(raw, reactions=parse_count(raw.get("reactions")),
                            comments=parse_count(raw.get("comments")), reposts=parse_count(raw.get("reposts")))
                key = item_key(item["author"], item["text"])
                if key in seen or not popular(item, min_reactions, min_comments):
                    continue
                seen.add(key)
                try:
                    link = engage.post_link(session, item["author"], engage.head_of(item["text"]))
                except (engage.EngageError, cdp.BrowserError) as error:
                    log(f"no link for a post by {item['author']}: {error}")
                    continue
                found.append({"key": key, "link": link, "author": item["author"], "text": item["text"],
                              "reactions": item["reactions"], "comments": item["comments"],
                              "reposts": item["reposts"], "media": media_of(item), "group": item["group"],
                              "source": url})
                if len(found) >= limit:
                    break
            if len(found) >= limit:
                break
            session.evaluate(f"window.scrollBy(0, {SCROLL_PIXELS})")
            time.sleep(SCROLL_PAUSE_SECONDS)
    return found


def _center_js(finder: str) -> str:
    return f"""(() => {{
      const el = {finder};
      if (!el) return null;
      el.scrollIntoView({{block: 'center'}});
      const box = el.getBoundingClientRect();
      if (!box.width || !box.height) return null;
      return {{x: box.x + box.width / 2, y: box.y + box.height / 2}};
    }})()"""


def _wait_point(session: cdp.Session, finder: str, seconds: float) -> dict | None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        point = session.evaluate(_center_js(finder))
        if point:
            return point
        time.sleep(0.8)
    return None


def _close_composer(session: cdp.Session) -> None:
    for kind in ("keyDown", "keyUp"):
        session.call("Input.dispatchKeyEvent", {"type": kind, "key": "Escape", "code": "Escape",
                                                "windowsVirtualKeyCode": 27})
    time.sleep(1.5)
    discard = session.evaluate(_center_js(
        f"Array.from(document.querySelectorAll('button')).find(b => (b.innerText || '').trim() === "
        f"{json.dumps(page.DISCARD_TEXT)})"))
    if discard:
        session.click_xy(discard["x"], discard["y"])
        time.sleep(1.5)


def repost_with_thoughts(session: cdp.Session, link: str, text: str, *, dry_run: bool = False) -> str:
    """Repost the post behind `link` with `text` on top; the new post's URL, or "" when not shown.

    Only the menu item that adds the account's own text is ever clicked, never an instant repost.
    With dry_run the text is typed and the submit button found, then the draft is discarded.
    """
    engage.open_post(session, link)
    button = _wait_point(session, (
        "Array.from(document.querySelectorAll('button'))"
        f".find(b => (b.getAttribute('aria-label') || '') === {json.dumps(page.REPOST_LABEL)})"),
        REPOST_STEP_SECONDS)
    if not button:
        raise TrendError("the post has no Repost button")
    session.click_xy(button["x"], button["y"])
    item = _wait_point(session, (
        "Array.from(document.querySelectorAll('[role=\"button\"]'))"
        f".find(e => (e.innerText || '').trim() === {json.dumps(page.REPOST_WITH_THOUGHTS_TEXT)})"),
        REPOST_STEP_SECONDS)
    if not item:
        raise TrendError("the Repost menu has no item for reposting with a text")
    session.click_xy(item["x"], item["y"])
    if not session.wait_for(f"!!document.querySelector({json.dumps(page.COMPOSER_EDITOR)})",
                            timeout=REPOST_STEP_SECONDS, interval=0.8):
        raise TrendError("the repost composer did not open")
    try:
        linkedin_ui.write_text(session, text)
    except linkedin_ui.PublishError as error:
        _close_composer(session)
        raise TrendError(str(error)) from None
    submit = _wait_point(session, (
        f"Array.from(document.querySelectorAll({json.dumps(page.COMPOSER_DIALOG + ' button')}))"
        f".find(b => (b.innerText || '').trim() === {json.dumps(page.REPOST_SUBMIT_TEXT)} && !b.disabled)"),
        REPOST_STEP_SECONDS)
    if not submit:
        _close_composer(session)
        raise TrendError("the repost composer has no enabled Repost button")
    if dry_run:
        _close_composer(session)
        return ""
    session.click_xy(submit["x"], submit["y"])
    for _ in range(REPOST_CONFIRM_SECONDS):
        time.sleep(1.0)
        closed = not session.evaluate(f"!!document.querySelector({json.dumps(page.COMPOSER_DIALOG)})")
        toast = any(session.deep_contains(done) for done in page.POST_DONE_TEXTS)
        if closed or toast:
            for _ in range(5):
                url = linkedin_ui._toast_url(session)  # noqa: SLF001 - the same toast as a new post
                if url:
                    return url
                time.sleep(1.0)
            return ""
    raise TrendError("the repost was not confirmed by the page")
