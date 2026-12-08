"""Drive the LinkedIn composer in the logged-in browser: text, image, metrics."""

import json
import re
import time
from pathlib import Path

from runner.browser import cdp
from runner.browser import linkedin_page as page

# JavaScript string literals of the selectors used inside the page scripts below.
DIALOG_JS = json.dumps(page.COMPOSER_DIALOG)
EDITOR_JS = json.dumps(page.COMPOSER_EDITOR)


class PublishError(RuntimeError):
    pass


class PublishUnconfirmed(PublishError):
    """Post was pressed, then the page did not confirm it or broke: the post may be out."""


# Screens of the activity page scrolled before a post counts as not there.
ACTIVITY_SCROLLS = 3


class PostNotFound(PublishError):
    """The activity page works, and none of its latest posts carries the text."""


def _button_rect(label: str) -> str:
    """JS that returns the centre of the visible, enabled button with this exact label."""
    return f"""(() => {{
        const buttons = Array.from(document.querySelectorAll('button'))
            .filter(b => (b.innerText || '').trim() === {json.dumps(label)} && !b.disabled);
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
    session.navigate(page.COMPOSE_URL)
    if not session.wait_for(f"!!document.querySelector({EDITOR_JS})", timeout=timeout, interval=0.8):
        raise PublishError("LinkedIn composer did not open")


def write_text(session: cdp.Session, text: str) -> None:
    focused = session.evaluate(f"""(() => {{
        const editor = document.querySelector({EDITOR_JS});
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
    typed = session.evaluate(f"(document.querySelector({EDITOR_JS}) || {{innerText: ''}}).innerText") or ""
    if len(typed.strip()) < len(text.strip()) * 0.7:
        raise PublishError(f"text did not land in the composer ({len(typed)} of {len(text)} chars)")


def _js_click(session: cdp.Session, label: str, attempts: int = 4, pause: float = 1.0) -> bool:
    """Click a button by its exact text, whatever its position on the page."""
    script = f"""(() => {{
        const button = Array.from(document.querySelectorAll('button'))
            .find(b => (b.innerText || '').trim() === {json.dumps(label)} && !b.disabled);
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
    area_js = json.dumps(page.ALT_TEXT_AREA)
    opened = session.evaluate(f"""(() => {{
        const button = Array.from(document.querySelectorAll('button'))
            .find(b => (b.getAttribute('aria-label') || '') === {json.dumps(page.ALT_TEXT_LABEL)});
        if (!button) return false;
        button.click();
        return true;
    }})()""")
    if not opened:
        return False
    if not session.wait_for(f"!!document.querySelector({area_js})", timeout=15, interval=0.5):
        return False
    filled = session.evaluate("""(() => {
        const area = document.querySelector(%s);
        if (!area) return false;
        const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(area), 'value').set;
        setter.call(area, %s);
        area.dispatchEvent(new Event('input', {bubbles: true}));
        area.dispatchEvent(new Event('change', {bubbles: true}));
        return area.value.length > 0;
    })()""" % (area_js, json.dumps(text)))
    if not filled:
        return False
    for label in page.ALT_TEXT_CONFIRM_LABELS:
        if _js_click(session, label):
            break
    session.wait_for(f"!document.querySelector({area_js})", timeout=10, interval=0.5)
    return True


def attach_image(session: cdp.Session, image_path: str | Path, alt_text: str = "", timeout: float = 60.0) -> None:
    path = str(Path(image_path).resolve())
    media_js = json.dumps(page.MEDIA_LABEL)
    clicked = session.evaluate(f"""(() => {{
        const scope = document.querySelector({DIALOG_JS}) || document;
        const button = Array.from(scope.querySelectorAll('button'))
            .find(b => (b.getAttribute('aria-label') || '') === {media_js}
                       || (b.innerText || '').trim() === {media_js});
        if (!button) return false;
        button.click();
        return true;
    }})()""")
    if not clicked:
        raise PublishError("Media button not found")
    if not session.wait_for(f"!!document.querySelector({json.dumps(page.FILE_INPUT)})", timeout=20, interval=0.5):
        raise PublishError("file input did not appear")
    session.set_file_input(page.FILE_INPUT, [path])
    if not session.wait_for(
        f"""Array.from(document.querySelectorAll('button'))
             .some(b => (b.innerText || '').trim() === {json.dumps(page.IMAGE_NEXT_LABEL)})""",
        timeout=timeout, interval=1.0,
    ):
        raise PublishError("image editor did not open")
    if alt_text:
        try:
            set_alt_text(session, alt_text[:1000])
        except Exception:  # noqa: BLE001 - alt text must never block publishing
            pass
    if not _click_label(session, page.IMAGE_NEXT_LABEL):
        raise PublishError("could not confirm the image editor")
    if not session.wait_for(
        f"""!!document.querySelector({EDITOR_JS})
             && Array.from(document.querySelectorAll({json.dumps(page.COMPOSER_DIALOG + " button")}))
             .some(b => (b.innerText || '').trim() === {json.dumps(page.POST_LABEL)} && !b.disabled)""",
        timeout=timeout, interval=1.0,
    ):
        raise PublishError("composer did not come back after the image step")


def prepare(session: cdp.Session, text: str, image_path: str | Path | None, alt_text: str = "") -> None:
    open_composer(session)
    write_text(session, text)
    if image_path:
        attach_image(session, image_path, alt_text)


def _toast_url(session: cdp.Session) -> str:
    """The href of the toast's "View post" link, or "" when there is none or the page does not answer.

    Other post links may be on the page after the composer closes (the feed), so only the link
    labelled like the toast's own button counts.
    """
    try:
        href = session.evaluate(f"""(() => {{
            const link = Array.from(document.querySelectorAll({json.dumps(page.POST_LINK)}))
                .find(a => (a.innerText || '').trim() === {json.dumps(page.POST_VIEW_LABEL)});
            return link ? link.href : '';
        }})()""")
    except Exception:  # noqa: BLE001 - the post is already out; the URL is looked up later
        return ""
    return str(href or "")


def publish(session: cdp.Session, text: str, image_path: str | Path | None, alt_text: str = "") -> str:
    """Publish and return the new post's URL from the success toast, or "" when the toast has none."""
    prepare(session, text, image_path, alt_text)
    if not _click_label(session, page.POST_LABEL):
        raise PublishError("Post button is not clickable")
    try:
        for _ in range(40):
            time.sleep(1.0)
            closed = not session.evaluate(f"!!document.querySelector({DIALOG_JS})")
            toast = any(session.deep_contains(done_text) for done_text in page.POST_DONE_TEXTS)
            if closed or toast:
                # The toast with its "View post" link shows up a moment after the dialog closes.
                for _ in range(5):
                    url = _toast_url(session)
                    if url:
                        return url
                    time.sleep(1.0)
                return ""
    except (cdp.BrowserError, OSError) as error:
        raise PublishUnconfirmed(f"the page broke after Post was pressed: {error}") from error
    raise PublishUnconfirmed("the post was not confirmed by the page")


def latest_post_url(session: cdp.Session, snippet: str) -> str:
    """Open the activity feed and return the URL of the post that carries our text.

    A fresh post has a card with its activity URN at once, but its analytics link only later,
    so the card comes first and the analytics links are the fallback for older layouts.
    """
    links_js = json.dumps(page.POST_ANALYTICS_LINK)
    probe = re.sub(r"\s+", " ", snippet).strip()[:45]
    session.navigate(page.ACTIVITY_URL)
    session.wait_for(f"document.querySelectorAll({json.dumps(page.POST_CARD)}).length > 0 "
                     f"|| document.querySelectorAll({links_js}).length > 0", timeout=45, interval=1.0)
    scan = """(() => {
        const probe = %s;
        for (const card of document.querySelectorAll(%s)) {
            const text = (card.innerText || '').replace(/\\s+/g, ' ');
            const match = (card.getAttribute('data-urn') || '').match(/activity:(\\d+)/);
            if (match && probe && text.includes(probe)) return match[1];
        }
        return '';
    })()""" % (json.dumps(probe[:30]), json.dumps(page.POST_CARD))
    activity = session.evaluate(scan)
    for _ in range(ACTIVITY_SCROLLS):
        if activity:
            break
        # Cards below the first screen render only once they are scrolled into view.
        session.evaluate("window.scrollBy(0, 1400)")
        time.sleep(2.0)
        activity = session.evaluate(scan)
    if activity:
        return page.POST_URL.format(activity=activity)
    if not session.evaluate(f"document.querySelectorAll({links_js}).length > 0"):
        if session.evaluate(f"document.querySelectorAll({json.dumps(page.POST_CARD)}).length > 0"):
            raise PostNotFound("none of the post cards on the activity page carries the text")
        raise PublishError("no post card or analytics link on the activity page")
    ids = session.evaluate("""Array.from(document.querySelectorAll(%s))
        .map(a => (a.href.match(/activity:(\\d+)/) || [])[1]).filter(Boolean)
        .filter((v, i, all) => all.indexOf(v) === i).slice(0, 6)""" % links_js) or []
    for activity in ids:
        url = page.POST_URL.format(activity=activity)
        session.navigate(url)
        time.sleep(2.5)
        body = session.evaluate("(document.body.innerText || '').replace(/\\s+/g, ' ')") or ""
        if probe and probe[:30] in body:
            return url
    raise PostNotFound("could not locate the published post")


def read_metrics(session: cdp.Session, url: str) -> dict:
    session.navigate(url)
    time.sleep(3.0)
    data = session.evaluate("""(() => {
        const toNumber = (raw) => {
            // A K or M multiplier counts only right after the number: the "m" of "3 comments" is not a million.
            const match = (raw || '').match(/(\\d[\\d.,]*)\\s*([kKmM])?(?![a-zA-Z])/);
            if (!match) return 0;
            const value = parseFloat(match[1].replace(/,/g, ''));
            if (!isFinite(value)) return 0;
            if (/[kK]/.test(match[2] || '')) return Math.round(value * 1000);
            if (/[mM]/.test(match[2] || '')) return Math.round(value * 1000000);
            return Math.round(value);
        };
        const buttons = Array.from(document.querySelectorAll('button'));
        const find = (patterns) => {
            for (const source of patterns) {
                const pattern = new RegExp(source, 'i');
                const button = buttons.find(b => pattern.test(b.getAttribute('aria-label') || ''));
                if (button) return button;
            }
            return {};
        };
        return {
            reactions: toNumber(find(%s).innerText),
            comments: toNumber(find(%s).innerText),
            reposts: toNumber(find(%s).innerText),
        };
    })()""" % (json.dumps(page.REACTIONS_LABELS), json.dumps(page.COMMENTS_LABELS),
               json.dumps(page.REPOSTS_LABELS)))
    return {
        "reactions": int(data.get("reactions") or 0),
        "comments": int(data.get("comments") or 0),
        "reposts": int(data.get("reposts") or 0),
    }
