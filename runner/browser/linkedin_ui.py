"""Drive the LinkedIn composer in the logged-in browser: text, image, metrics."""

import json
import re
import time
from pathlib import Path

from runner.browser import cdp

COMPOSE_URL = "https://www.linkedin.com/sharing/compose"
ACTIVITY_URL = "https://www.linkedin.com/in/me/recent-activity/all/"
DIALOG = 'dialog[data-testid="dialog"]'
EDITOR = DIALOG + ' .ProseMirror'


class PublishError(RuntimeError):
    pass


def _button_rect(label: str) -> str:
    """JS that returns the centre of the visible, enabled button with this exact label."""
    return f"""(() => {{
        const buttons = Array.from(document.querySelectorAll('button'))
            .filter(b => (b.innerText || '').trim() === {label!r} && !b.disabled);
        for (const button of buttons) {{
            const box = button.getBoundingClientRect();
            if (box.width > 0 && box.height > 0) return {{x: box.x + box.width / 2, y: box.y + box.height / 2}};
        }}
        return null;
    }})()"""


def _click_label(session: cdp.Session, label: str, attempts: int = 6, pause: float = 1.0) -> bool:
    """Click a control the way a person would: by its screen position, retried."""
    for _ in range(attempts):
        rect = session.evaluate(_button_rect(label))
        if rect:
            session.click_xy(rect["x"], rect["y"])
            return True
        time.sleep(pause)
    return False


def open_composer(session: cdp.Session, timeout: float = 45.0) -> None:
    session.navigate(COMPOSE_URL)
    if not session.wait_for(f"!!document.querySelector('{EDITOR}')", timeout=timeout, interval=0.8):
        raise PublishError("LinkedIn composer did not open")


def write_text(session: cdp.Session, text: str) -> None:
    focused = session.evaluate(f"""(() => {{
        const editor = document.querySelector('{EDITOR}');
        if (!editor) return false;
        editor.focus();
        const range = document.createRange();
        range.selectNodeContents(editor);
        range.collapse(false);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        return true;
    }})()""")
    if not focused:
        raise PublishError("composer editor is missing")
    session.insert_text(text)
    time.sleep(1.5)
    typed = session.evaluate(f"(document.querySelector('{EDITOR}') || {{innerText: ''}}).innerText") or ""
    if len(typed.strip()) < len(text.strip()) * 0.7:
        raise PublishError(f"text did not land in the composer ({len(typed)} of {len(text)} chars)")


def _js_click(session: cdp.Session, label: str, attempts: int = 4, pause: float = 1.0) -> bool:
    """Click a button by its exact text, whatever its position on the page."""
    script = f"""(() => {{
        const button = Array.from(document.querySelectorAll('button'))
            .find(b => (b.innerText || '').trim() === {label!r} && !b.disabled);
        if (!button) return false;
        button.click();
        return true;
    }})()"""
    for _ in range(attempts):
        if session.evaluate(script):
            return True
        time.sleep(pause)
    return False


def set_alt_text(session: cdp.Session, text: str) -> bool:
    """Put the image description (and the licence credit) into the alt field."""
    opened = session.evaluate("""(() => {
        const button = Array.from(document.querySelectorAll('button'))
            .find(b => (b.getAttribute('aria-label') || '') === 'Alternative text');
        if (!button) return false;
        button.click();
        return true;
    })()""")
    if not opened:
        return False
    if not session.wait_for(
        "!!document.querySelector('textarea[placeholder*=\"describe\" i]')", timeout=15, interval=0.5
    ):
        return False
    filled = session.evaluate("""(() => {
        const area = document.querySelector('textarea[placeholder*="describe" i]');
        if (!area) return false;
        const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(area), 'value').set;
        setter.call(area, %s);
        area.dispatchEvent(new Event('input', {bubbles: true}));
        area.dispatchEvent(new Event('change', {bubbles: true}));
        return area.value.length > 0;
    })()""" % json.dumps(text))
    if not filled:
        return False
    if not _js_click(session, "Add"):
        _js_click(session, "Save")
    session.wait_for("!document.querySelector('textarea[placeholder*=\"describe\" i]')", timeout=10, interval=0.5)
    return True


def attach_image(session: cdp.Session, image_path: str | Path, alt_text: str = "", timeout: float = 60.0) -> None:
    path = str(Path(image_path).resolve())
    clicked = session.evaluate("""(() => {
        const scope = document.querySelector('dialog[data-testid="dialog"]') || document;
        const button = Array.from(scope.querySelectorAll('button'))
            .find(b => (b.getAttribute('aria-label') || '') === 'Media' || (b.innerText || '').trim() === 'Media');
        if (!button) return false;
        button.click();
        return true;
    })()""")
    if not clicked:
        raise PublishError("Media button not found")
    if not session.wait_for("!!document.querySelector('input[type=file]')", timeout=20, interval=0.5):
        raise PublishError("file input did not appear")
    session.set_file_input("input[type=file]", [path])
    if not session.wait_for(
        """Array.from(document.querySelectorAll('button')).some(b => (b.innerText || '').trim() === 'Next')""",
        timeout=timeout, interval=1.0,
    ):
        raise PublishError("image editor did not open")
    if alt_text:
        try:
            set_alt_text(session, alt_text[:1000])
        except Exception:  # noqa: BLE001 - alt text must never block publishing
            pass
    if not _click_label(session, "Next"):
        raise PublishError("could not confirm the image editor")
    if not session.wait_for(
        f"""!!document.querySelector('{EDITOR}') && Array.from(document.querySelectorAll('{DIALOG} button'))
             .some(b => (b.innerText || '').trim() === 'Post' && !b.disabled)""",
        timeout=timeout, interval=1.0,
    ):
        raise PublishError("composer did not come back after the image step")


def prepare(session: cdp.Session, text: str, image_path: str | Path | None, alt_text: str = "") -> None:
    open_composer(session)
    write_text(session, text)
    if image_path:
        attach_image(session, image_path, alt_text)


def publish(session: cdp.Session, text: str, image_path: str | Path | None, alt_text: str = "") -> None:
    prepare(session, text, image_path, alt_text)
    if not _click_label(session, "Post"):
        raise PublishError("Post button is not clickable")
    for _ in range(40):
        time.sleep(1.0)
        closed = not session.evaluate(f"!!document.querySelector('{DIALOG}')")
        toast = session.deep_contains("Post successful") or session.deep_contains("View post")
        if closed or toast:
            return
    raise PublishError("the post was not confirmed by the page")


def latest_post_url(session: cdp.Session, snippet: str) -> str:
    """Open the activity feed and return the URL of the post that carries our text."""
    session.navigate(ACTIVITY_URL)
    if not session.wait_for(
        "document.querySelectorAll('a[href*=\"/analytics/post-summary/urn:li:activity:\"]').length > 0",
        timeout=45, interval=1.0,
    ):
        raise PublishError("no post analytics links on the activity page")
    ids = session.evaluate("""Array.from(document.querySelectorAll('a[href*="/analytics/post-summary/urn:li:activity:"]'))
        .map(a => (a.href.match(/activity:(\\d+)/) || [])[1]).filter(Boolean)
        .filter((v, i, all) => all.indexOf(v) === i).slice(0, 6)""") or []
    probe = re.sub(r"\s+", " ", snippet).strip()[:45]
    for activity in ids:
        url = f"https://www.linkedin.com/feed/update/urn:li:activity:{activity}/"
        session.navigate(url)
        time.sleep(2.5)
        body = session.evaluate("(document.body.innerText || '').replace(/\\s+/g, ' ')") or ""
        if probe and probe[:30] in body:
            return url
    raise PublishError("could not locate the published post")


def read_metrics(session: cdp.Session, url: str) -> dict:
    session.navigate(url)
    time.sleep(3.0)
    data = session.evaluate("""(() => {
        const toNumber = (raw) => {
            const match = (raw || '').match(/([\\d.,]+)/);
            if (!match) return 0;
            const value = parseFloat(match[1].replace(/,/g, ''));
            if (!isFinite(value)) return 0;
            if (/[kK]/.test(raw)) return Math.round(value * 1000);
            if (/[mM]/.test(raw)) return Math.round(value * 1000000);
            return Math.round(value);
        };
        const buttons = Array.from(document.querySelectorAll('button'));
        const find = (pattern) => buttons.find(b => pattern.test(b.getAttribute('aria-label') || ''));
        return {
            reactions: toNumber((find(/^Reaction button state/i) || find(/reactions? button/i) || {}).innerText),
            comments: toNumber((find(/^Comment$/i) || find(/^Comments?$/i) || {}).innerText),
            reposts: toNumber((find(/^Repost$/i) || {}).innerText),
        };
    })()""")
    return {
        "reactions": int(data.get("reactions") or 0),
        "comments": int(data.get("comments") or 0),
        "reposts": int(data.get("reposts") or 0),
    }
