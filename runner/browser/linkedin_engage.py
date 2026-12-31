"""Read comments and feed posts, reply, comment and like in the logged-in LinkedIn session.

Every selector and label comes from linkedin_page. Clicks go through real mouse events at the
element's position. A reply or comment counts only once its text shows up on the page; with
dry_run the text is typed, the send button is found, and the draft is cleared without sending.
"""

import hashlib
import json
import re
import time

from runner.browser import cdp
from runner.browser import linkedin_page as page

PAGE_SETTLE_SECONDS = 6.0
FEED_SCROLLS = 4
# How long a sent reply or comment may take to appear on the page.
CONFIRM_SECONDS = 20.0
TEXT_HEAD = 80
CHATS_LOOKED_AT = 20
CHAT_ROW_READS = 8
CHAT_OPEN_SECONDS = 15.0
MENU_OPEN_SECONDS = 10.0
FILE_UPLOAD_SECONDS = 60.0
MESSAGE_TEXT_LIMIT = 2000
# A post address carries its activity id: /feed/update/urn:li:activity:123..., /posts/name-share-123...
POST_ID = re.compile(r"(?:activity[:-]|share-|ugcPost[:-])(\d{15,})")

_COMMON = """
const short = (s, n) => (s || '').replace(/\\s+/g, ' ').trim().slice(0, n);
const center = (el) => {
  if (!el) return null;
  el.scrollIntoView({block: 'center', inline: 'center'});
  const box = el.getBoundingClientRect();
  if (!box.width || !box.height) return null;
  return {x: box.x + box.width / 2, y: box.y + box.height / 2};
};
const C = %s;
const ownComment = (node) => {
  // A comment node without the nested replies, so its author and text are its own.
  const copy = node.cloneNode(true);
  copy.querySelectorAll(C.COMMENT_NODE).forEach(inner => inner.remove());
  return copy;
};
const authorOf = (node) => {
  const own = ownComment(node);
  const button = Array.from(own.querySelectorAll('button')).find(b => {
    const label = b.getAttribute('aria-label') || '';
    return label.startsWith(C.COMMENT_AUTHOR_PREFIX) && label.endsWith(C.COMMENT_AUTHOR_SUFFIX);
  });
  if (!button) return '';
  const label = button.getAttribute('aria-label');
  return label.slice(C.COMMENT_AUTHOR_PREFIX.length, label.length - C.COMMENT_AUTHOR_SUFFIX.length);
};
const itemAuthor = (item) => {
  const menu = Array.from(item.querySelectorAll('button')).find(b => (b.getAttribute('aria-label') || '').startsWith(C.POST_AUTHOR_PREFIX));
  return menu ? menu.getAttribute('aria-label').slice(C.POST_AUTHOR_PREFIX.length) : '';
};
const findItem = (author, head) => Array.from(document.querySelectorAll(C.FEED_ITEM))
  .find(item => itemAuthor(item) === author && short(item.innerText, 4000).includes(head));
const focusEditorNear = (anchor) => {
  // true when an editor has the focus; otherwise the point of the visible editor (or its inactive
  // placeholder) closest below the anchor, to be clicked like a person would; null when there is none.
  const active = document.activeElement;
  if (active && active.isContentEditable) return true;
  if (!anchor) return null;
  const top = anchor.getBoundingClientRect().top;
  const editors = Array.from(document.querySelectorAll(C.COMMENT_EDITOR))
    .map(editor => ({editor: editor, box: editor.getBoundingClientRect()}))
    .filter(entry => entry.box.width && entry.box.height && entry.box.top >= top - 5)
    .sort((a, b) => a.box.top - b.box.top);
  if (!editors.length) return null;
  const editor = editors[0].editor;
  if (editor.isContentEditable) {
    editor.focus();
    if (document.activeElement === editor) return true;
  }
  return center(editor);
};
const submitNear = (editor) => {
  let box = editor;
  for (let hops = 0; box && hops < 8; hops++) {
    const button = Array.from(box.querySelectorAll('button'))
      .find(b => C.COMMENT_SUBMIT_TEXTS.includes((b.innerText || '').trim()) && !b.disabled);
    if (button) return button;
    box = box.parentElement;
  }
  return null;
};
"""

CONSTANTS = json.dumps({name: getattr(page, name) for name in (
    "FEED_ITEM", "POST_AUTHOR_PREFIX", "POST_UNLIKED", "COMMENT_LABEL", "REPLY_LABEL", "COMMENT_EDITOR",
    "COMMENT_SUBMIT_TEXTS", "COMMENT_NODE", "COMMENT_ID_PREFIX", "COMMENT_AUTHOR_PREFIX", "COMMENT_AUTHOR_SUFFIX",
    "PROMOTED_TEXT", "MENU_ITEM", "POST_COPY_LINK_TEXT", "CHAT_ITEM", "CHAT_NAME", "CHAT_LAST", "CHAT_UNREAD",
    "CHAT_OWN_PATTERN", "CHAT_LINK", "CHAT_TITLE", "CHAT_MENU_BUTTON", "CHAT_MENU_ITEM", "MARK_UNREAD_TEXT",
    "MESSAGE_NODE", "MESSAGE_SENT_NODE", "MESSAGE_BODY", "MESSAGE_EXTRAS", "MESSAGE_EDITOR", "MESSAGE_SEND_BUTTON",
    "MESSAGE_FILES", "MESSAGE_FILE_REMOVE", "FILE_READY_TEXT")})


class EngageError(RuntimeError):
    pass


def _js(body: str) -> str:
    return "(() => {" + (_COMMON % CONSTANTS) + body + "})()"


def head_of(text: str) -> str:
    """The start of a post's visible text, used to find the same post again on the page."""
    return re.sub(r"\s+", " ", text or "").strip()[:TEXT_HEAD]


def read_comments(session: cdp.Session, post_url: str) -> tuple[str, list[dict]]:
    """The post's author (the owner on their own post) and its top-level comments."""
    session.navigate(post_url)
    time.sleep(PAGE_SETTLE_SECONDS)
    session.evaluate("window.scrollBy(0, 1200)")
    time.sleep(2.0)
    data = session.evaluate(_js("""
      const owner = (() => {
        const menu = Array.from(document.querySelectorAll('button'))
          .find(b => (b.getAttribute('aria-label') || '').startsWith(C.POST_AUTHOR_PREFIX));
        return menu ? menu.getAttribute('aria-label').slice(C.POST_AUTHOR_PREFIX.length) : '';
      })();
      const comments = Array.from(document.querySelectorAll(C.COMMENT_NODE)).map(node => ({
        urn: node.id.slice(C.COMMENT_ID_PREFIX.length),
        author: authorOf(node),
        text: short(ownComment(node).textContent, 800),
        reply: !!node.parentElement && !!node.parentElement.closest(C.COMMENT_NODE),
      }));
      return {owner: owner, comments: comments};
    """)) or {}
    return str(data.get("owner") or ""), list(data.get("comments") or [])


def feed_items(session: cdp.Session, limit: int) -> list[dict]:
    """Posts in the feed with their author, text and whether the account already reacted."""
    session.navigate(page.FEED_URL)
    time.sleep(PAGE_SETTLE_SECONDS)
    for _ in range(FEED_SCROLLS):
        session.evaluate("window.scrollBy(0, 1400)")
        time.sleep(2.0)
    items = session.evaluate(_js("""
      return Array.from(document.querySelectorAll(C.FEED_ITEM)).map(item => ({
        author: itemAuthor(item),
        text: short(item.innerText, 1500),
        promoted: (item.innerText || '').includes(C.PROMOTED_TEXT),
        liked: !item.querySelector(C.POST_UNLIKED),
        commentable: !!Array.from(item.querySelectorAll('button')).find(b => b.getAttribute('aria-label') === C.COMMENT_LABEL),
      })).filter(item => item.author);
    """)) or []
    return items[:limit]


def _type_and_send(session: cdp.Session, anchor_js: str, text: str, dry_run: bool, on_send=None) -> bool:
    """Type into the comment editor near the anchor and press its send button; with dry_run, clear instead."""
    focused = session.evaluate(_js(f"return focusEditorNear({anchor_js});"))
    if isinstance(focused, dict):
        # An inactive placeholder: a click turns it into the editor.
        session.click_xy(focused["x"], focused["y"])
        time.sleep(1.5)
        focused = session.evaluate(_js(f"return focusEditorNear({anchor_js});")) is True
    if focused is not True:
        raise EngageError("no comment editor took the focus")
    return _send_typed(session, "submitNear(document.activeElement)", "C.COMMENT_NODE", text, dry_run, on_send)


def _send_typed(session: cdp.Session, button_js: str, sent_js: str, text: str, dry_run: bool, on_send) -> bool:
    session.insert_text(text)
    time.sleep(1.5)
    button = session.evaluate(_js(f"return center({button_js});"))
    if dry_run or not button:
        session.evaluate("(() => { document.execCommand('selectAll'); document.execCommand('delete'); })()")
    if not button:
        raise EngageError("the send button did not appear next to the editor")
    if dry_run:
        return True
    if on_send is not None:
        on_send()  # from here on the text may be out, whatever happens next
    session.click_xy(button["x"], button["y"])
    probe = json.dumps(head_of(text)[:60])
    deadline = time.monotonic() + CONFIRM_SECONDS
    while time.monotonic() < deadline:
        time.sleep(1.5)
        # The reply editor can sit inside the comment node: text still in an editor does not count.
        shown = session.evaluate(_js(f"""
          return Array.from(document.querySelectorAll({sent_js})).some(node => {{
            const copy = node.cloneNode(true);
            copy.querySelectorAll('[contenteditable="true"]').forEach(editor => editor.remove());
            return short(copy.textContent, 4000).includes({probe});
          }});
        """))
        if shown:
            return True
    return False


def reply(session: cdp.Session, comment_urn: str, text: str, *, dry_run: bool = False, on_send=None) -> bool:
    """Reply to one comment on the open post page; True once the reply shows up (or, dry, is ready)."""
    target = session.evaluate(_js(f"""
      const node = document.getElementById(C.COMMENT_ID_PREFIX + {json.dumps(comment_urn)});
      if (!node) return null;
      const button = Array.from(node.querySelectorAll('button'))
        .find(b => b.getAttribute('aria-label') === C.REPLY_LABEL && b.closest(C.COMMENT_NODE) === node);
      return center(button);
    """))
    if not target:
        raise EngageError(f"no Reply button for {comment_urn}")
    session.click_xy(target["x"], target["y"])
    time.sleep(2.0)
    anchor = f"document.getElementById(C.COMMENT_ID_PREFIX + {json.dumps(comment_urn)})"
    return _type_and_send(session, anchor, text, dry_run, on_send)


def _escape(session: cdp.Session) -> None:
    for kind in ("keyDown", "keyUp"):
        session.call("Input.dispatchKeyEvent", {"type": kind, "key": "Escape", "code": "Escape",
                                                "windowsVirtualKeyCode": 27})


def post_link(session: cdp.Session, author: str, text_head: str) -> str:
    """The link of a feed post, taken from its menu's copy-link item with the page clipboard captured."""
    session.evaluate("""(() => {
      window.__copiedLinks = [];
      const capture = (text) => { window.__copiedLinks.push(String(text)); return Promise.resolve(); };
      try {
        if (navigator.clipboard) navigator.clipboard.writeText = capture;
        else Object.defineProperty(navigator, 'clipboard', {value: {writeText: capture}, configurable: true});
      } catch (error) {}
    })()""")
    menu = session.evaluate(_js(f"""
      const item = findItem({json.dumps(author)}, {json.dumps(text_head)});
      if (!item) return null;
      return center(Array.from(item.querySelectorAll('button'))
        .find(b => b.getAttribute('aria-label') === C.POST_AUTHOR_PREFIX + {json.dumps(author)}));
    """))
    if not menu:
        raise EngageError(f"post by {author} is no longer in the feed")
    session.click_xy(menu["x"], menu["y"])
    time.sleep(1.5)
    copy = session.evaluate(_js("""
      return center(Array.from(document.querySelectorAll(C.MENU_ITEM))
        .find(item => (item.innerText || '').trim() === C.POST_COPY_LINK_TEXT));
    """))
    if not copy:
        _escape(session)
        raise EngageError(f"no copy-link item in the menu of the post by {author}")
    session.click_xy(copy["x"], copy["y"])
    time.sleep(1.5)
    links = session.evaluate("window.__copiedLinks || []") or []
    _escape(session)
    if not links or "://" not in str(links[-1]):
        raise EngageError(f"the copy-link item gave no link for the post by {author}")
    return str(links[-1])


def post_key_from_address(url: str) -> str:
    """Key of a post whose address has no id: its address without query, fragment or trailing slash,
    so tracking parameters that change from day to day give the same key."""
    bare = url.split("#", 1)[0].split("?", 1)[0].rstrip("/").lower()
    return "post:" + hashlib.sha1(bare.encode("utf-8")).hexdigest()[:16]


def open_post(session: cdp.Session, link: str) -> tuple[str, str]:
    """Open a post by any of its links; return its address and a stable key from its activity id."""
    session.navigate(link)
    time.sleep(PAGE_SETTLE_SECONDS)
    url = str(session.evaluate("location.href") or link)
    match = POST_ID.search(url)
    key = f"post:{match.group(1)}" if match else post_key_from_address(url)
    return url, key


def comment_here(session: cdp.Session, text: str, *, dry_run: bool = False, on_send=None) -> bool:
    """Comment on the post open in the page, through its editor (clicked awake when a placeholder).

    On other people's posts LinkedIn mounts the editor only after the post's Comment button is pressed.
    """
    has_editor = session.evaluate(_js("return !!document.querySelector(C.COMMENT_EDITOR);"))
    if not has_editor:
        button = session.evaluate(_js("""
          return center(Array.from(document.querySelectorAll('button')).find(b => b.getAttribute('aria-label') === C.COMMENT_LABEL));
        """))
        if not button:
            raise EngageError("the post page has neither a comment editor nor a Comment button")
        session.click_xy(button["x"], button["y"])
        for _ in range(8):
            time.sleep(1.0)
            if session.evaluate(_js("return !!document.querySelector(C.COMMENT_EDITOR);")):
                break
    return _type_and_send(session, "document.body", text, dry_run, on_send)


def like_here(session: cdp.Session, *, dry_run: bool = False) -> bool:
    """Like the post open in the page; True once its like button no longer shows 'no reaction'."""
    target = session.evaluate(_js("return center(document.querySelector(C.POST_UNLIKED));"))
    if not target:
        raise EngageError("the post has no unliked like button")
    if dry_run:
        return True
    session.click_xy(target["x"], target["y"])
    for _ in range(8):
        time.sleep(1.0)
        if session.evaluate(_js("return !document.querySelector(C.POST_UNLIKED);")):
            return True
    return False


def owner_name(session: cdp.Session, own_post_url: str = "") -> str:
    """The account owner's name: the author of one of their own published posts.

    The activity page is only the fallback when no own post is known: it can open with a repost,
    whose menu names the original author.
    """
    session.navigate(own_post_url or page.ACTIVITY_URL)
    time.sleep(PAGE_SETTLE_SECONDS)
    return str(session.evaluate(_js("""
      const menu = Array.from(document.querySelectorAll('button'))
        .find(b => (b.getAttribute('aria-label') || '').startsWith(C.POST_AUTHOR_PREFIX));
      return menu ? menu.getAttribute('aria-label').slice(C.POST_AUTHOR_PREFIX.length) : '';
    """)) or "")


def back_to_feed(session: cdp.Session) -> None:
    """Return to the feed, scrolled as when the posts were read, so the next posts are found again."""
    session.navigate(page.FEED_URL)
    time.sleep(PAGE_SETTLE_SECONDS)
    for _ in range(FEED_SCROLLS):
        session.evaluate("window.scrollBy(0, 1400)")
        time.sleep(2.0)


def _chat_row(session: cdp.Session, index: int) -> dict | None:
    row = None
    for _ in range(CHAT_ROW_READS):
        row = session.evaluate(_js(f"""
          const item = document.querySelectorAll(C.CHAT_ITEM)[{index}];
          if (!item) return null;
          item.scrollIntoView({{block: 'center'}});
          const textOf = (selector) => short((item.querySelector(selector) || {{}}).innerText, {MESSAGE_TEXT_LIMIT});
          return {{
            name: textOf(C.CHAT_NAME),
            own: new RegExp(C.CHAT_OWN_PATTERN).test(textOf(C.CHAT_LAST)),
            unread: !!item.querySelector(C.CHAT_UNREAD),
          }};
        """))
        if not row or row["name"]:
            break
        time.sleep(0.5)
    return row


def chat_rows(session: cdp.Session) -> list[dict]:
    session.navigate(page.MESSAGES_URL)
    time.sleep(PAGE_SETTLE_SECONDS)
    rows = []
    for index in range(CHATS_LOOKED_AT):
        row = _chat_row(session, index)
        if not row:
            break
        rows.append(row)
    if not rows:
        raise EngageError("no conversations on the messages page")
    return rows


def chat_messages(session: cdp.Session) -> list[dict]:
    return session.evaluate(_js(f"""
      return Array.from(document.querySelectorAll(C.MESSAGE_NODE)).map(node => {{
        const rest = node.cloneNode(true);
        rest.querySelectorAll(C.MESSAGE_BODY + ', ' + C.MESSAGE_EXTRAS).forEach(part => part.remove());
        return {{
          urn: node.dataset.eventUrn || '',
          own: node.matches(C.MESSAGE_SENT_NODE),
          text: short((node.querySelector(C.MESSAGE_BODY) || {{}}).innerText, {MESSAGE_TEXT_LIMIT}),
          attached: !!rest.textContent.trim() || !!rest.querySelector('img, video, audio, a[href]'),
        }};
      }});
    """)) or []


def _has_title(session: cdp.Session, name: str, timeout: float) -> bool:
    return session.wait_for(_js(f"""
      const title = document.querySelector(C.CHAT_TITLE);
      return !!title && short(title.innerText, {MESSAGE_TEXT_LIMIT}) === {json.dumps(name)};
    """), timeout=timeout)


def open_chat(session: cdp.Session, index: int, name: str) -> dict:
    row = _chat_row(session, index)
    if not row or row["name"] != name:
        raise EngageError("the list of conversations has changed")
    link = session.evaluate(_js(f"""
      return center(document.querySelectorAll(C.CHAT_ITEM)[{index}].querySelector(C.CHAT_LINK));
    """))
    if not link:
        raise EngageError("the conversation cannot be clicked")
    session.click_xy(link["x"], link["y"])
    if not _has_title(session, name, CHAT_OPEN_SECONDS) or not session.wait_for(
            _js("return !!document.querySelector(C.MESSAGE_NODE);"), timeout=CHAT_OPEN_SECONDS):
        raise EngageError("the conversation did not open")
    time.sleep(2.0)
    messages = chat_messages(session)
    if not messages or not messages[-1]["urn"]:
        raise EngageError("the messages of the conversation cannot be read")
    return {"name": name, "url": str(session.evaluate("location.href")), "messages": messages}


def mark_unread(session: cdp.Session, name: str) -> bool:
    if not _has_title(session, name, MENU_OPEN_SECONDS):
        return False
    for control in ("document.querySelector(C.CHAT_MENU_BUTTON)",
                    "Array.from(document.querySelectorAll(C.CHAT_MENU_ITEM))"
                    ".find(item => (item.innerText || '').trim() === C.MARK_UNREAD_TEXT)"):
        center_js = _js(f"return center({control});")
        if not session.wait_for(center_js, timeout=MENU_OPEN_SECONDS):
            return False
        point = session.evaluate(center_js)
        session.click_xy(point["x"], point["y"])
        time.sleep(1.5)
    return True


def answer_chat(session: cdp.Session, url: str, message_urn: str, text: str, *, file: str = "",
                dry_run: bool = False, on_send=None) -> bool:
    session.navigate(url)
    time.sleep(PAGE_SETTLE_SECONDS)
    messages = chat_messages(session)
    if not messages or messages[-1]["urn"] != message_urn:
        raise EngageError("the conversation has gone on since it was read")
    ready = session.evaluate(_js(f"""
      const editor = document.querySelector(C.MESSAGE_EDITOR);
      const draft = editor && short(editor.innerText, {MESSAGE_TEXT_LIMIT});
      if (!editor || document.querySelector(C.MESSAGE_FILE_REMOVE) || (draft && draft !== {json.dumps(text)})) return false;
      editor.focus();
      document.execCommand('selectAll');
      return document.activeElement === editor;
    """))
    if ready is not True:
        raise EngageError("the message editor is missing or holds an unsent draft")
    if file:
        session.set_file_input(page.MESSAGE_FILE_INPUT, [file])
        if not session.wait_for(_js("""
          return ((document.querySelector(C.MESSAGE_FILES) || {}).innerText || '').includes(C.FILE_READY_TEXT);
        """), timeout=FILE_UPLOAD_SECONDS):
            raise EngageError("the file was not attached")
    button_js = ("document.querySelector(C.MESSAGE_EDITOR).innerText.trim() "
                 "&& document.querySelector(C.MESSAGE_SEND_BUTTON)")
    sent = _send_typed(session, button_js, "C.MESSAGE_SENT_NODE", text, dry_run, on_send)
    if file and dry_run:
        session.evaluate(_js("document.querySelector(C.MESSAGE_FILE_REMOVE).click();"))
    return sent
