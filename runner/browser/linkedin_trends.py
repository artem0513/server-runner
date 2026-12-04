"""Find popular posts in the feed and post search, and save the image of an image post.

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

PAGE_SETTLE_SECONDS = 7.0
SCROLL_PIXELS = 1400
SCROLL_PAUSE_SECONDS = 2.5
# Feed and search pages keep only the posts near the screen, so each one is read while visible.
SCROLLS_PER_PAGE = 12
ITEM_TEXT_LIMIT = 3000
# After this many posts read with not a single counter, the page markup has changed: fail loudly.
MARKUP_CHECK_ITEMS = 20
# The saved image is rendered at this multiple of its on-page size, sharp enough to post again.
CAPTURE_SCALE = 2
# The image is checked for anything drawn over it at the inner points of a grid this many cells wide;
# a covered image is measured again after a pause, this many times, and otherwise not saved.
COVER_GRID = 8
COVER_ATTEMPTS = 5
COVER_PAUSE_SECONDS = 2.0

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
    "REPOST_LABEL", "SEE_MORE_TEXT", "POST_IMAGE_ALT")} | {"GRID": COVER_GRID})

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
  // Anything drawn over the image (a toast, a chat window) would end up in the saved picture:
  // every point of a grid over it must hit the image itself or an element that contains it.
  let covered = 0;
  for (let i = 1; i < C.GRID; i++) for (let j = 1; j < C.GRID; j++) {
    const top = document.elementFromPoint(box.x + box.width * i / C.GRID, box.y + box.height * j / C.GRID);
    if (!top || !(top === img || top.contains(img))) covered++;
  }
  // The screenshot clip is measured from the top of the document, the box from the window.
  return {x: box.x + window.scrollX, y: box.y + window.scrollY, width: box.width, height: box.height, covered};
})()"""


class TrendError(RuntimeError):
    pass


def capture_image(session: cdp.Session, author: str, text: str, destination: Path) -> bool:
    """Save the post's image as shown on the page, for its topic and author-mark check; False when none."""
    box = session.evaluate(_IMAGE_BOX % (_CONSTANTS, json.dumps(engage.head_of(text)), json.dumps(author)))
    if not box:
        return False
    time.sleep(1.0)
    # Measured again once the page has settled; an image gone by then is not saved at an old position.
    for _ in range(COVER_ATTEMPTS):
        box = session.evaluate(_IMAGE_BOX % (_CONSTANTS, json.dumps(engage.head_of(text)), json.dumps(author)))
        if not box:
            return False
        if not box.get("covered"):
            break
        time.sleep(COVER_PAUSE_SECONDS)
    else:
        return False
    shot = session.call("Page.captureScreenshot", {"format": "jpeg", "quality": 85, "clip": {
        "x": box["x"], "y": box["y"], "width": box["width"], "height": box["height"], "scale": CAPTURE_SCALE}})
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
    """text, image (exactly one image), gallery (several: never used again, only one could be checked) or video."""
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
                media_path = ""
                # The image is saved before the link is copied: copying shows a toast over the page.
                if media_dir is not None and media_of(item) == "image":
                    path = media_dir / f"{key.split(':')[-1]}.jpg"
                    try:
                        if capture_image(session, item["author"], item["text"], path):
                            media_path = str(path)
                        else:
                            log(f"the image of the post by {item['author']} is not saved: none, or covered")
                    except (cdp.BrowserError, KeyError, ValueError, OSError) as error:
                        log(f"could not save the image of the post by {item['author']}: {error}")
                try:
                    link = engage.post_link(session, item["author"], engage.head_of(item["text"]))
                except (engage.EngageError, cdp.BrowserError) as error:
                    log(f"no link for a post by {item['author']}: {error}")
                    if media_path:
                        Path(media_path).unlink(missing_ok=True)
                    continue
                found.append({"key": key, "link": link, "author": item["author"], "text": item["text"],
                              "reactions": item["reactions"], "comments": item["comments"],
                              "reposts": item["reposts"], "media": media_of(item), "source": url,
                              "media_path": media_path})
                if len(found) >= limit:
                    break
            if len(found) >= limit:
                break
            session.evaluate(f"window.scrollBy(0, {SCROLL_PIXELS})")
            time.sleep(SCROLL_PAUSE_SECONDS)
        if items_read >= MARKUP_CHECK_ITEMS and not counters_read:
            raise TrendError(f"{items_read} posts read without a single counter: the page markup has changed")
    return found
