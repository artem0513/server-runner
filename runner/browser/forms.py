"""Read any application form as a list of fields and carry out checked actions on it.

The page is described to the model by what a person sees: each visible field with its label,
type, whether it is required, its options and its current value, and the buttons. Every element
gets a data-sr-id, so the model's answer names elements by id and never by selector. A group of
radio buttons gets an id of its own ("g1"); its options keep theirs ("e7"), and the code picks an
option by its text.
"""

import json
import re
import time
from pathlib import Path

from runner.browser.cdp import BrowserError
from runner.browser.dou import CHALLENGE_FRAME

ID_ATTRIBUTE = "data-sr-id"
TEXT_LIMIT = 2500
MAX_FIELDS = 60
MAX_BUTTONS = 25
SETTLE_SECONDS = 2.5
# How long a click that opens another page may take to load before the next look at it.
LOAD_WAIT_SECONDS = 20
# How long a form may take to show an attached file.
UPLOAD_WAIT_SECONDS = 15
# Titles of a challenge page, and phrases a challenge shows; the job stops there and never tries to pass
# it. The bare word "captcha" counts only in the title: many forms carry a "protected by reCAPTCHA" note.
CHALLENGE_TITLE = re.compile(r"captcha|just a moment|attention required|access denied|are you a robot", re.IGNORECASE)
CHALLENGE_TEXT = re.compile(r"verify you are human|checking your browser|additional verification required|"
                            r"unusual traffic|press and hold|humans only", re.IGNORECASE)
# Besides DOU's challenge frames, a form may show the "I'm not a robot" box of reCAPTCHA v2. Its
# invisible variant (the badge in the corner) does not ask anything and does not count.
CHECKBOX_FRAME = "iframe[src*='recaptcha'][src*='anchor']:not([src*='size=invisible'])"
ELEMENT_ID = re.compile(r"e\d{1,5}")
# A typed phone number counts as kept when these last digits match: masks add spaces, brackets and
# the country code.
PHONE_DIGITS_COMPARED = 9
GROUP_ID = re.compile(r"g\d{1,4}")


class FormError(BrowserError):
    """An action the page did not take."""


SNAPSHOT_JS = r"""(() => {
  if (!document.body) return {url: location.href, host: location.hostname, title: document.title || '',
                               text: '', fields: [], buttons: [], errors: [], challenge_frame: false};
  const ATTR = %(attr)s;
  let counter = Number(document.body.getAttribute(ATTR + '-next') || 0);
  let groups = 0;
  const idOf = (el) => {
    if (!el.getAttribute(ATTR)) { el.setAttribute(ATTR, 'e' + (++counter)); }
    return el.getAttribute(ATTR);
  };
  const visible = (el) => {
    const style = getComputedStyle(el);
    const box = el.getBoundingClientRect();
    return style.visibility !== 'hidden' && style.display !== 'none' && (box.width > 0 || box.height > 0);
  };
  const shown = (f) => {
    const style = getComputedStyle(f); const box = f.getBoundingClientRect();
    return style.visibility !== 'hidden' && style.display !== 'none' && Number(style.opacity) > 0
      && box.width > 20 && box.height > 20 && box.bottom > 0 && box.right > 0
      && box.top < innerHeight && box.left < innerWidth;
  };
  const ANSWER_BLOCK = 12;
  const clean = (text, limit) => (text || '').replace(/\s+/g, ' ').trim().slice(0, limit);
  const labelOf = (el) => {
    const parts = [];
    if (el.id) {
      const label = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (label) parts.push(label.innerText);
    }
    const wrapping = el.closest('label');
    if (wrapping) parts.push(wrapping.innerText);
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) for (const id of labelledBy.split(/\s+/)) {
      const node = document.getElementById(id);
      if (node) parts.push(node.innerText);
    }
    parts.push(el.getAttribute('aria-label') || '', el.getAttribute('placeholder') || '');
    let text = clean([...new Set(parts.map(part => clean(part, 300)).filter(Boolean))].join(' | '), 300);
    if (!text) {
      let node = el.parentElement;
      for (let depth = 0; node && depth < 4 && !text; depth++, node = node.parentElement) {
        text = clean(node.innerText, 300);
      }
    }
    return text;
  };
  // What a list widget shows as chosen: the text around its input, without the label.
  const shownChoice = (el) => {
    const box = el.closest('[class*=control]') || el.parentElement;
    return el.tagName === 'INPUT' ? (box ? box.innerText : '') : el.innerText;
  };
  const questionOf = (el) => {
    const group = el.closest('fieldset, [role=group], [role=radiogroup]');
    const legend = group && group.querySelector('legend, [id*=label], h2, h3, h4');
    if (legend || group) return clean(legend ? legend.innerText : group.innerText, 300);
    // No container names the question: the smallest block holding every radio of the group does.
    const all = document.querySelectorAll('input[type=radio][name="' + CSS.escape(el.name) + '"]').length;
    let node = el.parentElement;
    while (node && node.querySelectorAll('input[type=radio][name="' + CSS.escape(el.name) + '"]').length < all) {
      node = node.parentElement;
    }
    return clean(node ? node.innerText : '', 300);
  };
  // A modal window, or one that keeps the focus to itself, blocks the page under it: only the window can
  // be used until it is closed.
  const root = [...document.querySelectorAll('dialog[open]')]
    .filter(d => visible(d) && (d.matches(':modal') || d.contains(document.activeElement))).pop() || document;
  const fields = [];
  const radioGroups = {};
  for (const el of root.querySelectorAll('input, select, textarea, [contenteditable="true"], [role=combobox], [role=listbox]')) {
    const type = (el.getAttribute('type') || (el.tagName === 'INPUT' ? 'text' : el.tagName)).toLowerCase();
    if (['hidden', 'submit', 'button', 'reset', 'image'].includes(type)) continue;
    if (type !== 'file' && !visible(el)) continue;
    const list = el.getAttribute('role') === 'combobox';
    // List widgets keep an empty input beside the real one to block an unfilled form; it is not a question.
    if (el.getAttribute('aria-hidden') === 'true' && !['file', 'checkbox', 'radio'].includes(type)) continue;
    if (el.getAttribute('role') === 'listbox' && root.querySelector('[role=combobox]')) continue;
    if (!list && el.closest('[role=combobox]') || list && el.querySelector('[role=combobox]')) continue;
    if (fields.length >= %(max_fields)d) break;
    const required = el.required || el.getAttribute('aria-required') === 'true';
    if (type === 'radio' && el.name) {
      const option = {id: idOf(el), option: clean(labelOf(el), 120), checked: el.checked};
      const group = radioGroups[el.name];
      if (group) { group.options.push(option); group.required = group.required || required; continue; }
      const field = {id: 'g' + (++groups), kind: 'radio_group', label: questionOf(el), required, options: [option]};
      radioGroups[el.name] = field;
      fields.push(field);
      continue;
    }
    // The label and the typed text belong to the input inside a list widget's wrapper.
    const typed = list && el.querySelector('input:not([type=hidden])') || el;
    const field = {id: idOf(el), kind: type === 'select' ? 'select' : list ? 'combobox' : type, label: labelOf(typed), required};
    if (type === 'select') {
      field.options = [...el.options].map(o => clean(o.text, 80)).slice(0, 40);
      field.value = clean(el.options[el.selectedIndex] ? el.options[el.selectedIndex].text : '', 80);
    } else if (type === 'radio' || type === 'checkbox') {
      field.checked = el.checked;
    } else if (type === 'file') {
      field.files = el.files ? el.files.length : 0;
    } else if (type === 'password') {
      field.value = el.value ? '(filled)' : '';
    } else if (list) {
      field.value = clean(typed.value || shownChoice(el), 200);
    } else {
      field.value = clean(el.value !== undefined ? el.value : el.innerText, 200);
    }
    fields.push(field);
  }
  const buttons = [];
  for (const el of root.querySelectorAll('button, [role=button], a[href], input[type=submit], input[type=button]')) {
    if (buttons.length >= %(max_buttons)d) break;
    if (!visible(el)) continue;
    const text = clean(el.innerText || el.value || el.getAttribute('aria-label') || '', 80);
    if (!text) continue;
    const href = el.tagName === 'A' ? (el.href || '') : '';
    // A real submit button of a form: a <button> without another type, or an input of type submit.
    const submit = !!el.form && ((el.tagName === 'BUTTON' && (el.getAttribute('type') || 'submit') === 'submit')
                                 || (el.tagName === 'INPUT' && el.type === 'submit'));
    const button = {id: idOf(el), text, href: href.slice(0, 200), submit,
                    disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true'};
    // A "Yes" or "No" button answers a question: it goes with the smallest block that says more.
    if (!submit && !href && /^(yes|no|так|ні|да|нет)$/i.test(text)) {
      let node = el.parentElement;
      while (node && node !== document.body && clean(node.innerText, 400).length < ANSWER_BLOCK) node = node.parentElement;
      button.question = clean(node ? node.innerText : '', 300);
    }
    buttons.push(button);
  }
  document.body.setAttribute(ATTR + '-next', String(counter));
  const frames = [...document.querySelectorAll(%(frames)s)].some(shown)
    || [...document.querySelectorAll(%(checkbox)s)].some(f => shown(f) && !f.closest('.grecaptcha-badge'));
  const errors = [...document.querySelectorAll('[role=alert], .error, [class*=error i], [aria-invalid=true]')]
    .filter(visible).map(e => clean(e.innerText || e.getAttribute('aria-label') || '', 160)).filter(Boolean).slice(0, 10);
  return {url: location.href, host: location.hostname, title: clean(document.title, 120),
          text: clean((root === document ? document.body : root).innerText, %(text_limit)d), fields, buttons, errors, challenge_frame: frames};
})()"""


def snapshot(session) -> dict:
    """The page as a list of fields and buttons; a page caught mid-navigation is read again."""
    for attempt in range(3):
        try:
            return _snapshot(session)
        except FormError:
            raise
        except BrowserError as error:
            if attempt == 2:
                raise FormError(f"the page could not be read: {error}") from error
            _wait_loaded(session)
    raise AssertionError("unreachable")


def _snapshot(session) -> dict:
    page = session.evaluate(SNAPSHOT_JS % {
        "attr": json.dumps(ID_ATTRIBUTE), "max_fields": MAX_FIELDS, "max_buttons": MAX_BUTTONS,
        "text_limit": TEXT_LIMIT, "frames": json.dumps(CHALLENGE_FRAME), "checkbox": json.dumps(CHECKBOX_FRAME)}) or {}
    page.setdefault("fields", [])
    page.setdefault("buttons", [])
    page.setdefault("errors", [])
    page["challenge"] = (bool(page.get("challenge_frame")) or bool(CHALLENGE_TITLE.search(page.get("title", "")))
                         or bool(CHALLENGE_TEXT.search(page.get("text", "")[:1500])))
    return page


def element(element_id: str) -> str:
    if not ELEMENT_ID.fullmatch(element_id or ""):
        raise FormError(f"not an element id: {element_id!r}")
    return f"document.querySelector('[{ID_ATTRIBUTE}=\"{element_id}\"]')"


def _evaluate(session, expression: str):
    """Evaluate on the page; a script error (the element went away, the page changed) is a FormError."""
    try:
        return session.evaluate(expression)
    except FormError:
        raise
    except BrowserError as error:
        raise FormError(str(error)) from error


def _wait_loaded(session) -> None:
    # The old page still says "complete" until the new one commits: wait a moment first, then for the load.
    time.sleep(SETTLE_SECONDS)
    session.wait_for("document.readyState === 'complete'", timeout=LOAD_WAIT_SECONDS)


def fill(session, element_id: str, value: str, digits_only: bool = False) -> None:
    """Replace the field's text with the value, the way typing does, and check it took.

    With digits_only (a phone field with a mask) only the digits have to match.
    """
    target = element(element_id)
    # A click focuses the field like a person would; when something covers it (a toast, an opened
    # list), focusing it directly is enough to type.
    if not session.click(target):
        _evaluate(session, f"(() => {{ const el = {target}; if (el) el.scrollIntoView({{block: 'center', behavior: 'instant'}}); }})()")
    focused = _evaluate(session, f"(() => {{ const el = {target}; if (!el) return false; el.focus(); "
                                 "if (el.select) el.select(); else document.execCommand('selectAll'); "
                                 "return document.activeElement === el; })()")
    if not focused:
        raise FormError(f"field {element_id} did not take the focus")
    session.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace",
                                            "windowsVirtualKeyCode": 8})
    session.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace",
                                            "windowsVirtualKeyCode": 8})
    session.insert_text(value)
    typed = str(_evaluate(session, f"(() => {{ const el = {target}; if (!el) return ''; "
                                   "return el.value !== undefined ? el.value : el.innerText; })()") or "")
    if digits_only:
        wanted = re.sub(r"\D", "", value)[-PHONE_DIGITS_COMPARED:]
        took = bool(wanted) and re.sub(r"\D", "", typed).endswith(wanted)
    else:
        took = typed.strip() == value.strip()
    if not took:
        raise FormError(f"field {element_id} did not keep the value")
    _evaluate(session, f"(() => {{ const el = {target}; if (el) el.blur(); }})()")


def select(session, element_id: str, option: str) -> str:
    """Choose a native select option by its visible text; the text of the option chosen.

    An exact match wins, then an option that starts with the text; a part of the text counts only
    when exactly one option contains it, so "No" never picks "Not authorized" by accident.
    """
    target = element(element_id)
    chosen = _evaluate(session, f"""(() => {{
      const el = {target};
      if (!el || el.tagName !== 'SELECT') return {{error: 'not a select'}};
      const want = {json.dumps(option.strip().casefold())};
      const text = (o) => o.text.trim().toLowerCase();
      const options = [...el.options];
      let match = options.find(o => text(o) === want) || options.find(o => text(o).startsWith(want));
      if (!match) {{
        const containing = options.filter(o => text(o).includes(want));
        if (containing.length === 1) match = containing[0];
      }}
      if (!match) return {{error: 'no such option'}};
      el.value = match.value;
      el.dispatchEvent(new Event('input', {{bubbles: true}}));
      el.dispatchEvent(new Event('change', {{bubbles: true}}));
      return {{chosen: match.text.trim()}};
    }})()""") or {}
    if "chosen" not in chosen:
        raise FormError(f"select {element_id}: {chosen.get('error', 'not chosen')}")
    return chosen["chosen"]


OPTIONS_JS = """[...document.querySelectorAll('[role=option]')].filter(o => {
  const box = o.getBoundingClientRect(); return box.width > 0 && box.height > 0 && getComputedStyle(o).visibility !== 'hidden'; })"""
OPTION_WAIT_SECONDS = 5
OPTIONS_SHOWN = 40


def _matching(options: list[str], want: str) -> int | None:
    """The option to press: the same text, else the one that starts with it, else the only one holding it."""
    texts, want = [" ".join(option.split()).casefold() for option in options], " ".join(want.split()).casefold()
    if not want:
        return None
    for found in ([index for index, text in enumerate(texts) if text == want][:1],
                  [index for index, text in enumerate(texts) if text.startswith(want)][:1],
                  [index for index, text in enumerate(texts) if want in text]):
        if len(found) == 1:
            return found[0]
    return None


def pick(session, element_id: str, option: str) -> str:
    """Choose an option of a list widget (role=combobox), which has no native options: open it, type, press.

    When nothing matches, the error names the options the list has, so the next step can use one of them.
    A field that offers no list at all takes free text and keeps what was typed.
    """
    # The typing field may sit inside the element that carries the role.
    target = f"(el => el && el.tagName !== 'INPUT' && el.querySelector('input:not([type=hidden])') || el)({element(element_id)})"
    texts = f"{OPTIONS_JS}.map(o => o.innerText.trim())"

    def offered(typed: str) -> list[str]:
        session.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace",
                                                "windowsVirtualKeyCode": 8})
        session.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace",
                                                "windowsVirtualKeyCode": 8})
        if typed:
            session.insert_text(typed)
        time.sleep(SETTLE_SECONDS / 2)
        session.wait_for(f"{OPTIONS_JS}.length > 0", timeout=OPTION_WAIT_SECONDS)
        return _evaluate(session, texts) or []

    if not session.click(target):
        _evaluate(session, f"(() => {{ const el = {target}; if (el) el.focus(); }})()")
    typing = _evaluate(session, f"(() => {{ const el = {target}; if (!el) return null; if (el.select) el.select(); "
                                "return el.tagName === 'INPUT' && !el.readOnly; })()")
    if typing is None:
        raise FormError(f"list {element_id} is gone")
    options = offered(option) if typing else _evaluate(session, texts) or []
    found = _matching(options, option)
    if found is None and typing:
        _evaluate(session, f"(() => {{ const el = {target}; if (el && el.select) el.select(); }})()")
        options = offered("")
        found = _matching(options, option)
    if not options and typing:
        session.insert_text(option)
        # A search list with no hits empties itself when the field is left.
        _evaluate(session, f"(() => {{ const el = {target}; if (el) el.blur(); }})()")
        time.sleep(SETTLE_SECONDS / 2)
        kept = _evaluate(session, f"(() => {{ const el = {target}; return el ? el.value : ''; }})()") or ""
        if kept.strip() == option.strip():
            return option
    if found is None:
        shown = "; ".join(" ".join(text.split())[:60] for text in options[:OPTIONS_SHOWN])
        raise FormError(f"list {element_id} has no option {option!r}; it offers: {shown or 'nothing'}")
    if not session.click(f"{OPTIONS_JS}[{found}]"):
        raise FormError(f"the option {options[found]!r} of {element_id} could not be pressed")
    time.sleep(SETTLE_SECONDS / 2)
    return " ".join(options[found].split())


def click(session, element_id: str) -> None:
    target = element(element_id)
    # A link that opens a new tab would leave this session on the old page: keep it in this tab.
    _evaluate(session, f"(() => {{ const el = {target}; if (el && el.closest('a')) "
                       "el.closest('a').removeAttribute('target'); })()")
    if not session.click(target):
        raise FormError(f"element {element_id} could not be clicked")
    _wait_loaded(session)


def set_checked(session, element_id: str, checked: bool) -> None:
    """Tick or untick a box or option and check the page took it."""
    target = element(element_id)
    state = _evaluate(session, f"(() => {{ const el = {target}; return el ? !!el.checked : null; }})()")
    if state is None:
        raise FormError(f"option {element_id} is gone")
    if bool(state) == checked:
        return
    # Custom boxes hide the input under their own drawing; the input's own click then does it.
    if not session.click(target):
        _evaluate(session, f"(() => {{ const el = {target}; if (el) el.click(); }})()")
    time.sleep(SETTLE_SECONDS / 2)
    now = _evaluate(session, f"(() => {{ const el = {target}; return el ? !!el.checked : null; }})()")
    if bool(now) != checked:
        raise FormError(f"option {element_id} did not change")


def upload(session, element_id: str, path: str) -> None:
    target = element(element_id)
    if not _evaluate(session, f"(() => {{ const el = {target}; return !!el && el.type === 'file'; }})()"):
        raise FormError(f"file field {element_id} is gone")
    try:
        session.set_file_input(f'[{ID_ATTRIBUTE}="{element_id}"]', [path])
    except BrowserError as error:
        raise FormError(str(error)) from error
    # Some forms take the file at once and put a fresh empty field in place: then its name shows on the page.
    attached = (f"(() => {{ const el = {target}; return !!(el && el.files && el.files.length === 1) "
                f"|| document.body.innerText.includes({json.dumps(Path(path).name)}); }})()")
    if not session.wait_for(attached, timeout=UPLOAD_WAIT_SECONDS):
        raise FormError(f"the CV was not attached to {element_id}")
    time.sleep(SETTLE_SECONDS)
