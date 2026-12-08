"""Read any application form as a list of fields and carry out checked actions on it.

The page is described to the model by what a person sees: each visible field with its label,
type, whether it is required, its options and its current value, and the buttons. Every element
gets a data-sr-id, so the model's answer names elements by id and never by selector.
"""

import json
import re
import time

from runner.browser.cdp import BrowserError

ID_ATTRIBUTE = "data-sr-id"
TEXT_LIMIT = 2500
MAX_FIELDS = 60
MAX_BUTTONS = 25
SETTLE_SECONDS = 2.5
# Titles of a challenge page, and phrases a challenge shows; the job stops there and never tries to pass
# it. The bare word "captcha" counts only in the title: many forms carry a "protected by reCAPTCHA" note.
CHALLENGE_TITLE = re.compile(r"captcha|just a moment|attention required|access denied|are you a robot", re.IGNORECASE)
CHALLENGE_TEXT = re.compile(r"verify you are human|checking your browser|additional verification required|"
                            r"unusual traffic|press and hold|humans only", re.IGNORECASE)


class FormError(BrowserError):
    """An action the page did not take or the model was not allowed to ask for."""


SNAPSHOT_JS = r"""(() => {
  const ATTR = %(attr)s;
  let counter = Number(document.body.getAttribute(ATTR + '-next') || 0);
  const idOf = (el) => {
    if (!el.getAttribute(ATTR)) { el.setAttribute(ATTR, 'e' + (++counter)); }
    return el.getAttribute(ATTR);
  };
  const visible = (el) => {
    const style = getComputedStyle(el);
    const box = el.getBoundingClientRect();
    return style.visibility !== 'hidden' && style.display !== 'none' && (box.width > 0 || box.height > 0);
  };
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
    const group = el.closest('fieldset, [role=group], [role=radiogroup]');
    if (group) {
      const legend = group.querySelector('legend, [id*=label], h2, h3');
      if (legend) parts.push(legend.innerText);
    }
    let text = clean(parts.filter(Boolean).join(' | '), 300);
    if (!text) {
      let node = el.parentElement;
      for (let depth = 0; node && depth < 4 && !text; depth++, node = node.parentElement) {
        text = clean(node.innerText, 300);
      }
    }
    return text;
  };
  const fields = [];
  const radioGroups = {};
  for (const el of document.querySelectorAll('input, select, textarea, [contenteditable="true"], [role=combobox], [role=listbox]')) {
    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'reset', 'image'].includes(type)) continue;
    if (type !== 'file' && !visible(el)) continue;
    if (fields.length >= %(max_fields)d) break;
    const field = {id: idOf(el), kind: type === 'select' ? 'select' : type, label: labelOf(el),
                   required: el.required || el.getAttribute('aria-required') === 'true'};
    if (type === 'select') {
      field.options = [...el.options].map(o => clean(o.text, 80)).slice(0, 40);
      field.value = clean(el.options[el.selectedIndex] ? el.options[el.selectedIndex].text : '', 80);
    } else if (type === 'radio' || type === 'checkbox') {
      field.checked = el.checked;
      field.option = clean(labelOf(el), 120);
      if (type === 'radio' && el.name) {
        const key = el.name;
        if (radioGroups[key]) { radioGroups[key].options.push({id: field.id, option: field.option, checked: el.checked}); continue; }
        field.kind = 'radio_group';
        field.options = [{id: field.id, option: field.option, checked: el.checked}];
        radioGroups[key] = field;
      }
    } else if (type === 'file') {
      field.files = el.files ? el.files.length : 0;
    } else if (type === 'password') {
      field.value = el.value ? '(filled)' : '';
    } else {
      field.value = clean(el.value !== undefined ? el.value : el.innerText, 200);
    }
    fields.push(field);
  }
  const buttons = [];
  for (const el of document.querySelectorAll('button, [role=button], a[href], input[type=submit], input[type=button]')) {
    if (buttons.length >= %(max_buttons)d) break;
    if (!visible(el)) continue;
    const text = clean(el.innerText || el.value || el.getAttribute('aria-label') || '', 80);
    if (!text) continue;
    buttons.push({id: idOf(el), text, disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true'});
  }
  document.body.setAttribute(ATTR + '-next', String(counter));
  const frames = [...document.querySelectorAll("iframe[src*='recaptcha'][src*='bframe'], iframe[src*='challenges.cloudflare.com'], iframe[src*='hcaptcha.com']")]
    .some(f => { const s = getComputedStyle(f); const b = f.getBoundingClientRect();
                 return s.visibility !== 'hidden' && s.display !== 'none' && b.width > 20 && b.height > 20
                        && b.bottom > 0 && b.top < innerHeight; });
  const errors = [...document.querySelectorAll('[role=alert], .error, [class*=error i], [aria-invalid=true]')]
    .filter(visible).map(e => clean(e.innerText || e.getAttribute('aria-label') || '', 160)).filter(Boolean).slice(0, 10);
  return {url: location.href, host: location.hostname, title: clean(document.title, 120),
          text: clean(document.body ? document.body.innerText : '', %(text_limit)d),
          fields, buttons, errors, challenge_frame: frames};
})()"""


def snapshot(session) -> dict:
    page = session.evaluate(SNAPSHOT_JS % {"attr": json.dumps(ID_ATTRIBUTE), "max_fields": MAX_FIELDS,
                                           "max_buttons": MAX_BUTTONS, "text_limit": TEXT_LIMIT}) or {}
    page.setdefault("fields", [])
    page.setdefault("buttons", [])
    page["challenge"] = (bool(page.get("challenge_frame")) or bool(CHALLENGE_TITLE.search(page.get("title", "")))
                         or bool(CHALLENGE_TEXT.search(page.get("text", "")[:1500])))
    return page


def element(element_id: str) -> str:
    if not re.fullmatch(r"e\d{1,5}", element_id or ""):
        raise FormError(f"not an element id: {element_id!r}")
    return f"document.querySelector('[{ID_ATTRIBUTE}=\"{element_id}\"]')"


def fill(session, element_id: str, value: str) -> None:
    """Replace the field's text with the value, the way typing does, and check it took."""
    target = element(element_id)
    # A click focuses the field like a person would; when something covers it (a toast, an opened
    # list), focusing it directly is enough to type.
    if not session.click(target):
        session.evaluate(f"{target}.scrollIntoView({{block: 'center'}})")
    focused = session.evaluate(f"(() => {{ const el = {target}; el.focus(); "
                               "if (el.select) el.select(); else document.execCommand('selectAll'); "
                               "return document.activeElement === el; })()")
    if not focused:
        raise FormError(f"field {element_id} did not take the focus")
    session.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace",
                                            "windowsVirtualKeyCode": 8})
    session.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace",
                                            "windowsVirtualKeyCode": 8})
    session.insert_text(value)
    typed = session.evaluate(f"(() => {{ const el = {target}; return el.value !== undefined ? el.value : el.innerText; }})()")
    if (typed or "").strip() != value.strip():
        raise FormError(f"field {element_id} holds {str(typed)[:40]!r} instead of the value")
    session.evaluate(f"{target}.blur()")


def select(session, element_id: str, option: str) -> None:
    """Choose a native select option by its visible text."""
    target = element(element_id)
    chosen = session.evaluate(f"""(() => {{
      const el = {target};
      if (!el || el.tagName !== 'SELECT') return 'not a select';
      const want = {json.dumps(option.strip().casefold())};
      const match = [...el.options].find(o => o.text.trim().toLowerCase() === want)
        || [...el.options].find(o => o.text.trim().toLowerCase().includes(want));
      if (!match) return 'no such option';
      el.value = match.value;
      el.dispatchEvent(new Event('input', {{bubbles: true}}));
      el.dispatchEvent(new Event('change', {{bubbles: true}}));
      return 'ok';
    }})()""")
    if chosen != "ok":
        raise FormError(f"select {element_id}: {chosen}")


def click(session, element_id: str) -> None:
    # A link that opens a new tab would leave this session on the old page: keep it in this tab.
    session.evaluate(f"(() => {{ const el = {element(element_id)}; if (el && el.closest('a')) "
                     "el.closest('a').removeAttribute('target'); })()")
    if not session.click(element(element_id)):
        raise FormError(f"element {element_id} could not be clicked")
    time.sleep(SETTLE_SECONDS)


def set_checked(session, element_id: str, checked: bool) -> None:
    state = session.evaluate(f"!!{element(element_id)}.checked")
    if bool(state) != checked:
        click(session, element_id)


def upload(session, element_id: str, path: str) -> None:
    element(element_id)
    session.set_file_input(f'[{ID_ATTRIBUTE}="{element_id}"]', [path])
    count = session.evaluate(f"({element(element_id)}.files || []).length")
    if count != 1:
        raise FormError(f"the CV was not attached to {element_id}")
    time.sleep(SETTLE_SECONDS)
