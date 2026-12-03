"""Find popular posts in the feed and post search, and repost a post with the account's own text.

Reading never clicks anything that changes the account: it scrolls, expands truncated texts and
takes each post's link from its menu's copy-link item. Every selector and label comes from
linkedin_page.
"""

import base64
import hashlib
import json
import re
import time
from pathlib import Path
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
# After this many posts read with not a single counter, the page markup has changed: fail loudly.
MARKUP_CHECK_ITEMS = 20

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
      images: Array.from(item.querySelectorAll('img')).filter(img => img.alt === C.POST_IMAGE_ALT).length,
    };
  }).filter(item => item.author);
})()"""

_CONSTANTS = json.dumps({name: getattr(page, name) for name in (
    "FEED_ITEM", "POST_AUTHOR_PREFIX", "PROMOTED_TEXT", "REACTION_BUTTON_PREFIX", "COMMENT_LABEL",
    "REPOST_LABEL", "SEE_MORE_TEXT", "POST_IMAGE_ALT")})

_IMAGE_BOX = """(() => {
  const C = %s;
  const head = %s, author = %s;
  const short = (s, n) => (s || '').replace(/\\s+/g, ' ').trim().slice(0, n);
  const item = Array.from(document.querySelectorAll(C.FEED_ITEM)).find(item => {
    const menu = Array.from(item.querySelectorAll('button'))
      .find(b => (b.getAttribute('aria-label') || '') === C.POST_AUTHOR_PREFIX + author);
    return menu && short(item.innerText, 4000).includes(head);
  });
  const images = item ? Array.from(item.querySelectorAll('img')).filter(img => img.alt === C.POST_IMAGE_ALT) : [];
  if (images.length !== 1) return null;
  const img = images[0];
  img.scrollIntoView({block: 'center'});
  const box = img.getBoundingClientRect();
  if (box.width < 50 || box.height < 50) return null;
  // The screenshot clip is measured from the top of the document, the box from the window.
  return {x: box.x + window.scrollX, y: box.y + window.scrollY, width: box.width, height: box.height};
})()"""


class TrendError(RuntimeError):
    pass


class RepostUncertain(TrendError):
    """The submit button was pressed but the page did not confirm: the repost may be live."""


def capture_image(session: cdp.Session, author: str, text: str, destination: Path) -> bool:
    """Save the post's image as shown on the page, for the topic check of a repost; False when none."""
    box = session.evaluate(_IMAGE_BOX % (_CONSTANTS, json.dumps(engage.head_of(text)), json.dumps(author)))
    if not box:
        return False
    time.sleep(1.0)
    # Measured again once the page has settled; an image gone by then is not saved at an old position.
    box = session.evaluate(_IMAGE_BOX % (_CONSTANTS, json.dumps(engage.head_of(text)), json.dumps(author)))
    if not box:
        return False
    shot = session.call("Page.captureScreenshot", {"format": "jpeg", "quality": 85, "clip": {
        "x": box["x"], "y": box["y"], "width": box["width"], "height": box["height"], "scale": 1}})
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(base64.b64decode(shot["data"]))
    return True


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
    """text, image (exactly one image), gallery (several: never reposted, only one could be checked) or video."""
    if item.get("video"):
        return "video"
    images = int(item.get("images") or 0)
    return "gallery" if images > 1 else "image" if images == 1 else "text"


def source_urls(queries: list[str], include_feed: bool = True) -> list[str]:
    urls = [page.FEED_URL] if include_feed else []
    urls.extend(page.CONTENT_SEARCH_URL.format(keywords=quote(query)) for query in queries)
    return urls


def popular(item: dict, min_reactions: int, min_comments: int) -> bool:
    return item["reactions"] >= min_reactions or item["comments"] >= min_comments


def collect(session: cdp.Session, urls: list[str], *, min_reactions: int, min_comments: int,
            known: set[str], limit: int, log=lambda message: None, media_dir: Path | None = None) -> list[dict]:
    """Popular posts on these pages, each with its link; posts whose key is in `known` are skipped.

    With media_dir, the image of an image post is saved there as <key>.jpg (`media_path`).
    """
    found: list[dict] = []
    seen = set(known)
    items_read = counters_read = 0
    for url in urls:
        if len(found) >= limit:
            break
        session.navigate(url)
        time.sleep(PAGE_SETTLE_SECONDS)
        for _ in range(SCROLLS_PER_PAGE):
            for raw in session.evaluate(_READ_ITEMS % (_CONSTANTS, ITEM_TEXT_LIMIT)) or []:
                if raw.get("promoted"):
                    continue
                items_read += 1
                if any((raw.get(name) or "").strip() for name in ("reactions", "comments", "reposts")):
                    counters_read += 1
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
                entry = {"key": key, "link": link, "author": item["author"], "text": item["text"],
                         "reactions": item["reactions"], "comments": item["comments"],
                         "reposts": item["reposts"], "media": media_of(item), "source": url, "media_path": ""}
                if media_dir is not None and entry["media"] == "image":
                    path = media_dir / f"{key.split(':')[-1]}.jpg"
                    try:
                        if capture_image(session, item["author"], item["text"], path):
                            entry["media_path"] = str(path)
                    except (cdp.BrowserError, KeyError, ValueError, OSError) as error:
                        log(f"could not save the image of the post by {item['author']}: {error}")
                found.append(entry)
                if len(found) >= limit:
                    break
            if len(found) >= limit:
                break
            session.evaluate(f"window.scrollBy(0, {SCROLL_PIXELS})")
            time.sleep(SCROLL_PAUSE_SECONDS)
        if items_read >= MARKUP_CHECK_ITEMS and not counters_read:
            raise TrendError(f"{items_read} posts read without a single counter: the page markup has changed")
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


def repost_with_thoughts(session: cdp.Session, link: str, text: str, *, dry_run: bool = False,
                         screenshot: str = "") -> str:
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
    # The item is clicked as an element, not at a screen position: the instant-repost item sits right
    # next to it, and a menu still moving must never turn this click into an instant repost.
    finder = ("Array.from(document.querySelectorAll('[role=\"button\"]'))"
              f".find(e => (e.innerText || '').trim() === {json.dumps(page.REPOST_WITH_THOUGHTS_TEXT)})")
    if not _wait_point(session, finder, REPOST_STEP_SECONDS):
        raise TrendError("the Repost menu has no item for reposting with a text")
    time.sleep(1.0)
    if not session.evaluate(f"(() => {{ const el = {finder}; if (!el) return false; el.click(); return true; }})()"):
        raise TrendError("the item for reposting with a text went away")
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
        if screenshot:
            # The editor may sit below the embedded post: the evidence shot shows the typed text.
            session.evaluate(f"(() => {{ const e = document.querySelector({json.dumps(page.COMPOSER_EDITOR)});"
                             " if (e) e.scrollIntoView({block: 'center'}); return !!e; })()")
            time.sleep(0.5)
            session.screenshot(screenshot)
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
    raise RepostUncertain("the repost was not confirmed by the page")
