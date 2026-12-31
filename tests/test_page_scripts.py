"""The page scripts of the poster and the invitations, run in a real headless Chrome on invented pages.

These pages imitate only the structure the jobs depend on (the values in runner/browser/linkedin_page.py);
they prove that the scripts and the DevTools calls work, not that LinkedIn still looks like this.
Skipped when no Chrome is installed; SERVER_RUNNER_TEST_CHROME points at a specific binary.
"""

import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from runner.browser import cdp, forms, linkedin_engage, linkedin_page, linkedin_ui  # noqa: E402
from runner.scout import scout_linkedin  # noqa: E402

CHROME_CANDIDATES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome")
WINDOWS_CHROME = Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe"
START_SECONDS = 30


def chrome_binary() -> str | None:
    configured = os.environ.get("SERVER_RUNNER_TEST_CHROME")
    if configured:
        return configured
    for name in CHROME_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found
    return str(WINDOWS_CHROME) if WINDOWS_CHROME.exists() else None


COMPOSER = """<!doctype html><html><head><meta charset="utf-8"></head><body>
<div id="image-step" style="display:none">
  <button aria-label="Alternative text">Alt</button>
  <div id="alt"></div>
  <button id="next">Next</button>
</div>
<dialog open data-testid="dialog" style="position:static">
  <div class="ProseMirror" contenteditable="true" style="min-height:40px"></div>
  <button aria-label="Media"><span>Media</span></button>
  <button aria-label="Expand content types" onclick="document.getElementById('poll').hidden=false">+</button>
  <a hidden id="poll" aria-label="Poll" onclick="showPoll()">Poll</a>
  <button id="post">Post</button>
</dialog>
<script>
window.__result = {};
function showPoll() {
  const form = document.createElement('dialog');
  form.dataset.testid = 'dialog';
  form.innerHTML = '<textarea maxlength="140"></textarea><input maxlength="30"><input maxlength="30">' +
    '<button id="add">+ Add option</button><button id="done">Done</button>';
  document.body.appendChild(form);
  form.showModal();
  form.querySelector('#add').onclick = () => form.querySelector('#add').before(document.createElement('input'));
  form.querySelector('#done').onclick = () => {
    const values = Array.from(form.querySelectorAll('textarea,input'), e => e.value);
    window.__result.poll = values;
    form.remove();
    if (location.search.includes('missing')) values.pop();
    for (const value of values) {
      const line = document.createElement('p');
      line.textContent = value;
      dialog.appendChild(line);
    }
  };
}
const stuck = location.search.includes('stuck');
const dialog = document.querySelector('dialog');
const step = document.getElementById('image-step');
const post = document.getElementById('post');
document.querySelector('[aria-label="Media"]').onclick = () => {
  const input = document.createElement('input');
  input.type = 'file';
  input.onchange = () => {
    window.__result.file = input.files[0] ? input.files[0].name : '';
    post.disabled = true;
    step.style.display = 'block';
  };
  document.body.appendChild(input);
};
document.querySelector('[aria-label="Alternative text"]').onclick = () => {
  const area = document.createElement('textarea');
  area.placeholder = 'Describe this image';
  const add = document.createElement('button');
  add.innerText = 'Add';
  add.onclick = () => { window.__result.alt = area.value; area.remove(); add.remove(); };
  document.getElementById('alt').append(area, add);
};
document.getElementById('next').onclick = () => { step.style.display = 'none'; post.disabled = false; };
post.onclick = () => {
  window.__result.text = document.querySelector('.ProseMirror').innerText;
  if (stuck) return;
  dialog.remove();
  // The feed behind the composer shows other posts at once; only the toast's link is ours.
  const older = document.createElement('a');
  older.href = 'https://example.invalid/feed/update/urn:li:activity:111/';
  older.innerText = 'An older post';
  document.body.appendChild(older);
  // The success toast arrives a moment later, with a link to the new post.
  setTimeout(() => { const toast = document.createElement('div');
    toast.innerHTML = 'Post successful. <a href="https://example.invalid/feed/update/urn:li:activity:999/">View post</a>';
    document.body.appendChild(toast); }, 100);
};
</script></body></html>"""

METRICS = """<!doctype html><html><body>
<button aria-label="Reaction button state: no reaction">12</button>
<button aria-label="Comment">3 comments</button>
<button aria-label="Repost">1.2K reposts</button>
<button aria-label="Send">Send</button>
</body></html>"""

ACTIVITY_CARDS = """<!doctype html><html><body>
<div data-urn="urn:li:activity:111"><p>An older post about caching</p></div>
<div data-urn="urn:li:activity:333"><p>Queues decouple producers from consumers.</p></div>
</body></html>"""

ACTIVITY = """<!doctype html><html><body>
<a href="https://example.invalid/analytics/post-summary/urn:li:activity:111/">stats</a>
<a href="https://example.invalid/analytics/post-summary/urn:li:activity:222/">stats</a>
<a href="https://example.invalid/analytics/post-summary/urn:li:activity:111/">stats again</a>
</body></html>"""

METRICS_SHORT = """<!doctype html><html><body>
<button aria-label="Reaction button state: like">3M</button>
<button aria-label="Comments">1 comment</button>
<button aria-label="Repost">Repost</button>
</body></html>"""

POST_PAGE = """<!doctype html><html><body><p>{text}</p></body></html>"""

SEARCH = """<!doctype html><html><body><ul>
<li><div><span>Example Person</span><span> • 2nd</span></div>
  <div>IT Recruiter at Example Staffing · Kyiv, Ukraine</div>
  <a aria-label="Invite Example Person to connect"
     href="https://example.invalid/preload/search-custom-invite/?vanityName=example-person">Connect</a></li>
<li><div><span>Twice Linked</span><span> • 2nd</span></div><div>Technical recruiter · Lviv, Ukraine</div>
  <a aria-label="Invite Twice Linked to connect"
     href="https://example.invalid/preload/search-custom-invite/?vanityName=twice-linked">Connect</a>
  <a aria-label="Invite Twice Linked to connect" href="https://example.invalid/?vanityName=twice-linked&x=1">+</a></li>
<li><div>Too short</div>
  <a aria-label="Invite Short to connect" href="https://example.invalid/?vanityName=short">Connect</a></li>
<li><div><span>Other Person</span><span> • 3rd</span></div><div>Talent partner, remote teams</div>
  <a aria-label="Follow Other Person" href="https://example.invalid/in/other">Follow</a></li>
</ul>
<section>
  <div><span>Alpha Person</span><span> • 2nd</span><div>Sourcing partner · Riga, Latvia</div>
    <a aria-label="Invite Alpha Person to connect"
       href="https://example.invalid/preload/search-custom-invite/?vanityName=alpha-person">Connect</a></div>
  <a aria-label="Invite Beta Person to connect"
     href="https://example.invalid/preload/search-custom-invite/?vanityName=beta-person">Beta Person, hiring</a>
</section></body></html>"""

SEARCH_BUTTONS = """<!doctype html><html><body><main>
<div><a href="https://example.invalid/in/gamma-person/?mini=1"><div>
  <div><span>Gamma Person</span><span> • 2nd</span></div><div>IT Recruiter at Example Staffing</div><div>Kyiv, Ukraine</div>
  <div><div><button role="link" aria-label="Invite Gamma Person to connect"><span>Connect</span></button></div></div>
</div></a></div>
<div><a href="https://example.invalid/in/delta-person/"><div>
  <div><span>Delta Person</span><span> • 2nd</span></div><div>Technical Recruiter</div><div>Lviv, Ukraine</div>
  <div><button aria-label="Pending, click to withdraw invitation sent to Delta Person">Pending</button></div>
</div></a></div>
<div><a href="https://example.invalid/in/epsilon-person/"><div>
  <div><span>Epsilon Person</span><span> • 3rd+</span></div><div>Talent Acquisition Partner</div><div>Warsaw, Poland</div>
  <div><button role="link" aria-label="Invite Epsilon Person to connect"><span>Connect</span></button></div>
  <div>""" + "Hires engineers for product teams. " * 20 + """Now at Lastline Staffing</div>
</div></a></div>
</main></body></html>"""

INVITE = """<!doctype html><html><body>
<div id="dialog"><h2>Add a note to your invitation</h2>
  <button id="add">Add a note</button>
  <button id="plain">Send without a note</button>
</div>
<script>
window.__result = {};
const mode = new URLSearchParams(location.search).get('mode') || '';
const dialog = document.getElementById('dialog');
function sent(note) {
  window.__result = {note: note};
  if (mode === 'limit') { dialog.innerHTML = "<p>You've reached the weekly invitation limit</p>"; return; }
  if (mode !== 'stays') dialog.remove();
}
document.getElementById('plain').onclick = () => sent('');
document.getElementById('add').onclick = () => {
  const area = document.createElement('textarea');
  const send = document.createElement('button');
  send.innerText = 'Send';
  send.onclick = () => sent(area.value);
  dialog.append(area, send);
};
</script></body></html>"""


def tiny_png() -> bytes:
    """A valid 1x1 PNG, so an <img> that loads reports a natural width."""
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b""))


IMAGE_PAGE = """<!doctype html><html><body>
<img id="pic" src="dot.png">
<script>
const pic = document.getElementById('pic');
window.__image = 'pending';
pic.onload = () => { window.__image = 'loaded'; };
pic.onerror = () => { window.__image = 'blocked'; };
</script></body></html>"""


EDITOR_JS = """
window.__sent = [];
const stuck = location.search.includes('stuck');
function openEditor(host, submitText, onSend) {
  const box = document.createElement('div');
  const editor = document.createElement('div');
  editor.setAttribute('contenteditable', 'true');
  editor.setAttribute('role', 'textbox');
  editor.setAttribute('aria-label', 'Text editor for creating comment');
  editor.style.minHeight = '30px';
  const tools = document.createElement('div');
  tools.innerHTML = '<button aria-label="Show Emoji Picker">:)</button>';
  box.append(editor, tools);
  host.appendChild(box);
  editor.addEventListener('input', () => {
    localStorage.setItem('draft', editor.innerText.trim());
    if (!tools.querySelector('.send') && editor.innerText.trim()) {
      const send = document.createElement('button');
      send.className = 'send';
      send.innerText = submitText;
      send.onclick = () => { if (stuck) return; window.__sent.push(editor.innerText.trim());
        localStorage.setItem('sent', JSON.stringify(JSON.parse(localStorage.getItem('sent') || '[]').concat([editor.innerText.trim()]))); onSend(editor.innerText.trim()); editor.innerText = ''; };
      tools.appendChild(send);
    }
  });
  if (!location.search.includes('nofocus')) editor.focus();
}
let nextId = 100;
function commentNode(author, text) {
  const node = document.createElement('div');
  node.id = 'replaceableComment_urn:li:comment:(activity:5,' + (nextId++) + ')';
  node.innerHTML = '<button aria-label="View more options for ' + author + '\u2019s comment."></button><p></p>';
  node.querySelector('p').innerText = text;
  return node;
}
"""

ENGAGE_FEED = """<!doctype html><html><head><meta charset="utf-8"></head><body><div role="list">
<div role="listitem" id="dana"><button aria-label="Open control menu for post by Dana Reed" class="menu">...</button>
  <p>Idempotent consumers make retries safe, but only if the dedupe key survives a restart.</p>
  <button aria-label="Reaction button state: no reaction">12</button>
  <button aria-label="Comment">3</button></div>
<div role="listitem" id="ad"><span>Promoted</span><button aria-label="Open control menu for post by Ad Corp" class="menu">...</button>
  <p>Buy our cloud now and save a lot of money on every deployment.</p>
  <button aria-label="Reaction button state: no reaction">1</button><button aria-label="Comment">0</button></div>
</div>
<script>""" + EDITOR_JS + """
for (const item of document.querySelectorAll('[role="listitem"]')) {
  item.querySelector('button[aria-label^="Reaction"]').onclick = (event) => event.target.setAttribute('aria-label', 'Reaction button state: Like');
  // Like the real feed: the comment button only shows other comments, no editor.
  item.querySelector('button[aria-label="Comment"]').onclick = () => item.appendChild(commentNode('Somebody', 'An older comment'));
  item.querySelector('button.menu').onclick = () => {
    const menu = document.createElement('div');
    menu.setAttribute('role', 'menu');
    menu.innerHTML = '<div role="menuitem">Save</div><div role="menuitem">Copy link to post</div>';
    menu.children[1].onclick = () => { navigator.clipboard.writeText(location.href.replace('engage-feed.html', 'engage-target.html')); menu.remove(); };
    document.body.appendChild(menu);
  };
}
</script></body></html>"""

ENGAGE_TARGET = """<!doctype html><html><head><meta charset="utf-8"></head><body>
<button aria-label="Open control menu for post by Dana Reed">...</button>
<p>Idempotent consumers make retries safe, but only if the dedupe key survives a restart.</p>
<button id="like" aria-label="Reaction button state: no reaction">12</button>
<button id="comment" aria-label="Comment">3</button>
<div id="editor-host"></div>
<script>""" + EDITOR_JS + """
document.getElementById('like').onclick = (event) => event.target.setAttribute('aria-label', 'Reaction button state: Like');
// Like a LinkedIn post page: an inactive placeholder that becomes the editor when clicked.
// Another person's post page: no editor until the post's Comment button mounts a placeholder.
const host = document.getElementById('editor-host');
function mountPlaceholder() {
  if (document.getElementById('placeholder')) return;
  host.innerHTML = '<div id="placeholder" role="textbox" aria-label="Text editor for creating comment" style="min-height:30px;border:1px solid #999">Add a comment...</div>';
  document.getElementById('placeholder').onclick = (event) => {
    event.target.remove();
    openEditor(host, 'Comment', (text) => document.body.appendChild(commentNode('Owner Name', text)));
  };
}
document.getElementById('comment').onclick = () => setTimeout(mountPlaceholder, 300);
if (location.search.includes('mounted')) mountPlaceholder();
</script></body></html>"""

ENGAGE_POST = """<!doctype html><html><head><meta charset="utf-8"></head><body>
<button aria-label="Open control menu for post by Owner Name">...</button><p>My post about retry budgets.</p>
<div id="replaceableComment_urn:li:comment:(activity:5,1)">
  <button aria-label="View more options for Dana Reed’s comment."></button><p>How do you size the budget per dependency?</p>
  <button aria-label="Reply">Reply</button>
  <div id="replaceableComment_urn:li:comment:(activity:5,2)">
    <button aria-label="View more options for Owner Name’s comment."></button><p>Nested answer by the owner</p>
    <button aria-label="Reply">Reply</button></div>
</div>
<div id="replaceableComment_urn:li:comment:(activity:5,3)">
  <button aria-label="View more options for Owner Name’s comment."></button><p>A comment by the owner</p>
  <button aria-label="Reply">Reply</button></div>
<script>""" + EDITOR_JS + """
for (const node of document.querySelectorAll('[id^="replaceableComment_"]')) {
  const reply = Array.from(node.querySelectorAll('button')).find(b => b.getAttribute('aria-label') === 'Reply' && b.closest('[id^="replaceableComment_"]') === node);
  reply.onclick = () => openEditor(node, 'Reply', (text) => node.appendChild(commentNode('Owner Name', text)));
}
</script></body></html>"""


CHATS = """<!doctype html><html><head><meta charset="utf-8"></head><body>
<ul id="list" style="height:90px;overflow:auto;margin:0;padding:0"></ul><div id="thread"></div>
<script>
window.__sent = [];
const option = (name) => location.search.includes(name);
const chats = [
  {name: 'Dana Reed 🇺🇦', last: 'Dana: No roles\\nnow', unread: true, messages: [['u1', 0, 'Hi  Dana, I decided\\nto add you 🙂'], ['u2', 1, 'No roles\\n\\nnow']]},
  {name: 'Kim Lee', last: 'You: Hi Kim', messages: [['k1', 0, 'Hi Kim']]},
  {name: 'Youssef Ali', last: 'Youssef: see the file', messages: [['y1', 0, 'Hi'], ['y2', 1, null, 'job.pdf'], ['y3', 1, 'Nice to meet you', 'job.pdf']]}];
const drawRow = (item, chat) => {
  item.innerHTML = '<div class="msg-conversation-listitem__link"><h3 class="msg-conversation-listitem__participant-names"></h3>' +
    '<p class="msg-conversation-card__message-snippet"></p></div>';
  item.querySelector('h3').innerText = chat.name;
  const last = item.querySelector('p');
  last.innerText = chat.last;
  last.classList.toggle('msg-conversation-card__message-snippet--unread', !!chat.unread);
  item.firstChild.onclick = () => { chat.unread = false; drawRow(item, chat); location.hash = chats.indexOf(chat); };
};
const watcher = new IntersectionObserver(entries => entries.filter(e => e.isIntersecting && !e.target.children.length)
  .forEach(e => drawRow(e.target, chats[Number(e.target.dataset.index)])), {root: list});
if (!option('empty')) chats.forEach((chat, index) => {
  const item = document.createElement('li');
  item.className = 'msg-conversation-listitem';
  item.style.height = '80px';
  item.dataset.index = index;
  list.appendChild(item);
  watcher.observe(item);
});
const drawMessage = (urn, received, text, file) => {
  const node = document.createElement('div');
  node.className = 'msg-s-event-listitem' + (received ? ' msg-s-event-listitem--other' : '');
  node.dataset.eventUrn = urn;
  node.innerHTML = '<a class="msg-s-event-listitem__link" href="#me">View profile</a><div class="msg-s-event-listitem__actions-container">React</div>' +
    '<div class="msg-reactions-reaction-summary-presenter__container">1</div>';
  if (text !== null) { const body = document.createElement('p'); body.className = 'msg-s-event-listitem__body'; body.innerText = text; node.appendChild(body); }
  if (file) { const link = document.createElement('div'); link.innerText = file; node.appendChild(link); }
  document.getElementById('messages').appendChild(node);
};
function drawThread() {
  if (!location.hash) return;
  const chat = chats[Number(location.hash.slice(1))];
  thread.innerHTML = '<div class="msg-title-bar"><h2 class="msg-entity-lockup__entity-title"></h2><button class="msg-thread-actions__control">...</button><div id="menu"></div></div>' +
    '<div id="messages"></div><form class="msg-form" onsubmit="return false"><div class="msg-form__attachment-list"></div>' +
    '<div class="msg-form__contenteditable" contenteditable="true" style="min-height:30px"></div>' +
    '<input type="file" accept="image/*"><input id="files" type="file" accept="image/*,.pdf,.doc"><button class="msg-form__send-button" disabled>Send</button></form>';
  thread.querySelector('h2').innerText = chat.name;
  if (!option('late')) chat.messages.forEach(message => drawMessage(...message));
  thread.querySelector('.msg-thread-actions__control').onclick = () => {
    menu.innerHTML = (option('nomenu') ? [] : ['Star', 'Mark as unread']).map(text => '<div class="msg-thread-actions__dropdown-option" role="button">' + text + '</div>').join('');
    if (menu.children[1]) menu.children[1].onclick = () => { chat.unread = true; menu.innerHTML = '';
      drawRow(document.querySelector('[data-index="' + chats.indexOf(chat) + '"]'), chat); };
  };
  const editor = thread.querySelector('.msg-form__contenteditable'), send = thread.querySelector('.msg-form__send-button');
  editor.oninput = () => { send.disabled = option('nosend') || !editor.innerText.trim(); };
  const added = thread.querySelector('.msg-form__attachment-list');
  files.onchange = () => { added.innerHTML = files.files[0].name + '<p>Uploading</p><button>x</button>';
    added.querySelector('button').onclick = () => { added.innerHTML = ''; files.value = ''; };
    if (option('blur')) { editor.blur(); getSelection().removeAllRanges(); }
    if (!option('slow')) setTimeout(() => { added.querySelector('p').innerText = 'Attached'; send.disabled = false; }, 200); };
  if (option('draft')) editor.innerText = 'My own unsent words';
  if (option('mine')) editor.innerText = "Thanks for your reply! Let's stay in touch 🙂";
  send.onclick = () => { window.__sent.push(editor.innerText.trim() + (added.innerText ? ' + ' + added.firstChild.data : ''));
    if (!option('stuck')) { drawMessage('sent', false, editor.innerText.trim()); editor.innerText = ''; } };
}
addEventListener('hashchange', drawThread);
drawThread();
</script></body></html>"""


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def fast_time():
    """linkedin_ui and scout_linkedin pause between steps for a real page; the invented pages react at once."""
    return types.SimpleNamespace(sleep=lambda seconds: time.sleep(min(seconds, 0.05)), monotonic=time.monotonic,
                                 time=time.time, strftime=time.strftime)


# An application form with what real ones do: a modal cookie window, a list widget with the empty twin
# input that blocks an unfilled form, and a file field that is replaced once it has taken the file.
FORM = """<!doctype html><html><head><meta charset="utf-8"></head><body>
<form onsubmit="return false">
<label for="name">Full name*</label><input id="name" required>
<label id="country-label" for="country">Country*</label>
<div class="select__control"><div id="chosen">Select...</div>
  <input id="country" role="combobox" aria-labelledby="country-label" aria-required="true">
  <input required tabindex="-1" aria-hidden="true" style="opacity:0;width:100px" value=""></div>
<div id="list" role="listbox"></div>
<label for="cv">CV</label><span id="files"><input id="cv" type="file"></span>
<label for="team">Team</label><div role="combobox"><input id="team"></div>
<div><p>Can you work from Bucharest?</p><div><button type="button">Yes</button><button type="button">No</button></div></div>
<button>Submit application</button></form>
<dialog id="cookies"><p>We use cookies</p><button onclick="cookies.close()">Decline all</button></dialog>
<script>
const names = ['Poland', 'Romania', 'Oman', 'Ukraine'], country = document.getElementById('country');
function show() { list.innerHTML = '';
  for (const name of names.filter(n => n.toLowerCase().includes(country.value.toLowerCase()))) {
    const o = document.createElement('div'); o.setAttribute('role', 'option'); o.textContent = name;
    o.onclick = () => { chosen.textContent = name; country.value = ''; list.innerHTML = ''; }; list.appendChild(o); } }
country.onclick = show; country.oninput = show;
cv.onchange = () => { const n = cv.files[0].name; files.innerHTML = '<input type="file">' + n; };
if (location.search === '?trap') {
  cookies.show();
  addEventListener('focusin', e => { if (cookies.open && !cookies.contains(e.target)) cookies.querySelector('button').focus(); });
} else cookies.showModal();
</script></body></html>"""


@unittest.skipUnless(chrome_binary(), "no Chrome installed")
class PageScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pages = Path(tempfile.mkdtemp(prefix="server-runner-pages-"))
        cls.profile = Path(tempfile.mkdtemp(prefix="server-runner-chrome-"))
        for name, text in (("composer.html", COMPOSER), ("metrics.html", METRICS), ("metrics-short.html", METRICS_SHORT), ("activity.html", ACTIVITY), ("activity-cards.html", ACTIVITY_CARDS),
                           ("search.html", SEARCH), ("search-buttons.html", SEARCH_BUTTONS), ("invite.html", INVITE), ("engage-feed.html", ENGAGE_FEED),
                           ("engage-post.html", ENGAGE_POST), ("form.html", FORM), ("engage-target.html", ENGAGE_TARGET),
                           ("chats.html", CHATS),
                           ("post-111.html", POST_PAGE.format(text="An older post about caching")),
                           ("post-222.html", POST_PAGE.format(text="Queues decouple producers from consumers."))):
            (cls.pages / name).write_text(text, encoding="utf-8")
        (cls.pages / "image.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        (cls.pages / "dot.png").write_bytes(tiny_png())
        (cls.pages / "image-page.html").write_text(IMAGE_PAGE, encoding="utf-8")
        cls.port = free_port()
        command = [chrome_binary(), "--headless=new", f"--remote-debugging-port={cls.port}",
                   f"--user-data-dir={cls.profile}", "--no-first-run", "--no-default-browser-check",
                   "--disable-gpu", "--window-size=1200,900", "about:blank"]
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            command.insert(1, "--no-sandbox")
        cls.chrome = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + START_SECONDS
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cls.port}/json/version", timeout=2):
                    break
            except OSError:
                if time.monotonic() > deadline or cls.chrome.poll() is not None:
                    cls.tearDownClass()
                    raise unittest.SkipTest("Chrome did not open its debugging port")
                time.sleep(0.3)

    @classmethod
    def tearDownClass(cls):
        cls.chrome.terminate()
        try:
            cls.chrome.wait(timeout=15)
        except subprocess.TimeoutExpired:
            cls.chrome.kill()
            cls.chrome.wait(timeout=15)
        for folder in (cls.pages, cls.profile):
            shutil.rmtree(folder, ignore_errors=True)

    def setUp(self):
        self.session = cdp.attach(self.port)
        self.addCleanup(self.session.close)
        self.session.call("Page.enable")
        self.session.call("Runtime.enable")
        for target in (linkedin_ui, scout_linkedin, linkedin_engage):
            patcher = patch.object(target, "time", fast_time())
            patcher.start()
            self.addCleanup(patcher.stop)

    def url(self, name, query=""):
        return (self.pages / name).as_uri() + query

    def use(self, **values):
        for name, value in values.items():
            patcher = patch.object(linkedin_page, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def result(self):
        return self.session.evaluate("window.__result")

    # --- application forms ----------------------------------------------------------------------
    def test_a_form_behind_a_cookie_window_with_a_list_widget_and_a_replaced_file_field(self):
        with patch.object(forms, "SETTLE_SECONDS", 0.2):
            self.session.navigate(self.url("form.html", "?trap"))
            # Not modal, but it takes the focus back from every field.
            self.assertEqual([button["text"] for button in forms.snapshot(self.session)["buttons"]], ["Decline all"])
            self.session.navigate(self.url("form.html"))
            page = forms.snapshot(self.session)
            # Under a modal window nothing else can be used, so only the window is offered.
            self.assertEqual((page["fields"], [button["text"] for button in page["buttons"]]), ([], ["Decline all"]))
            forms.click(self.session, page["buttons"][0]["id"])
            page = forms.snapshot(self.session)
            self.assertEqual([(field["kind"], field["label"], field["required"]) for field in page["fields"]],
                             [("text", "Full name*", True), ("combobox", "Country*", True),
                              ("file", "CV", False), ("combobox", "Team", False)])
            self.assertEqual([(button["text"], button.get("question")) for button in page["buttons"]],
                             [("Yes", "Can you work from Bucharest? YesNo"), ("No", "Can you work from Bucharest? YesNo"),
                              ("Submit application", None)])
            name, country, cv, team = (field["id"] for field in page["fields"])
            forms.fill(self.session, name, "Owner Name")
            with self.assertRaisesRegex(forms.FormError, "it offers: Poland; Romania; Oman; Ukraine"):
                forms.pick(self.session, country, "Bucharest")
            self.assertEqual(forms.pick(self.session, country, "Romania"), "Romania")
            # No list opens here: the field takes free text.
            self.assertEqual(forms.pick(self.session, team, "Platform"), "Platform")
            forms.upload(self.session, cv, str(self.pages / "image.jpg"))
            page = forms.snapshot(self.session)
            self.assertEqual(page["fields"][0]["value"], "Owner Name")
            self.assertEqual(page["fields"][1]["value"], "Romania")
            self.assertEqual(self.session.evaluate("team.value"), "Platform")
            self.assertIn("image.jpg", page["text"])

    # --- poster -------------------------------------------------------------------------------
    def test_publish_types_the_text_attaches_the_image_with_alt_text_and_posts(self):
        self.use(COMPOSE_URL=self.url("composer.html"))
        text = "Queues decouple producers from consumers.\n\nThat is why retries stay cheap."
        url = linkedin_ui.publish(self.session, text, self.pages / "image.jpg", "A queue diagram. Image: CC0")
        self.assertEqual(url, "https://example.invalid/feed/update/urn:li:activity:999/")
        result = self.result()
        self.assertEqual(result["file"], "image.jpg")
        self.assertEqual(result["alt"], "A queue diagram. Image: CC0")
        self.assertEqual(" ".join(result["text"].split()), " ".join(text.split()))
        self.assertFalse(self.session.evaluate(f"!!document.querySelector({json.dumps(linkedin_page.COMPOSER_DIALOG)})"))

    def test_a_composer_that_does_not_close_is_a_publish_error(self):
        self.use(COMPOSE_URL=self.url("composer.html", "?stuck"))
        with self.assertRaisesRegex(linkedin_ui.PublishError, "not confirmed"):
            linkedin_ui.publish(self.session, "A short post about caches.", None)
        self.assertEqual(self.result()["text"].strip(), "A short post about caches.")

    def test_native_poll_and_no_post_when_attachment_is_incomplete(self):
        question = "Which part is saturated?"
        options = ["Queue", "Connection pool", "Worker", "Disk"]
        poll = {"question": question, "options": options}
        self.use(COMPOSE_URL=self.url("composer.html"))
        text = "Requests slow down at noon.\n\nThe pool is full and the queue is empty.\n\n#dotnet"
        url = linkedin_ui.publish(self.session, text, None, poll=poll)
        self.assertIn("999", url)
        self.assertEqual(self.result()["poll"], [question, *options])
        self.assertNotIn("file", self.result())
        self.use(COMPOSE_URL=self.url("composer.html", "?missing"))
        with self.assertRaises(linkedin_ui.PublishError):
            linkedin_ui.publish(self.session, "Diagnose this slowdown.", None, poll=poll)
        self.assertNotIn("text", self.result())

    def test_a_missing_composer_is_a_publish_error(self):
        self.use(COMPOSE_URL=self.url("metrics.html"))
        with self.assertRaisesRegex(linkedin_ui.PublishError, "composer did not open"):
            linkedin_ui.open_composer(self.session, timeout=2)

    def test_metrics_are_read_from_the_counter_labels(self):
        self.assertEqual(linkedin_ui.read_metrics(self.session, self.url("metrics.html")),
                         {"reactions": 12, "comments": 3, "reposts": 1200})
        # A letter of the word after the number ("comment", "like") is not a K or M multiplier.
        self.assertEqual(linkedin_ui.read_metrics(self.session, self.url("metrics-short.html")),
                         {"reactions": 3000000, "comments": 1, "reposts": 0})

    def test_a_fresh_post_is_found_by_its_card_before_any_analytics_link(self):
        self.use(ACTIVITY_URL=self.url("activity-cards.html"), POST_URL="https://example.invalid/post/{activity}")
        url = linkedin_ui.latest_post_url(self.session, "Queues decouple producers from consumers. And more.")
        self.assertEqual(url, "https://example.invalid/post/333")

    def test_the_published_post_is_found_by_its_text(self):
        self.use(ACTIVITY_URL=self.url("activity.html"), POST_URL=self.pages.as_uri() + "/post-{activity}.html")
        url = linkedin_ui.latest_post_url(self.session, "Queues decouple producers from consumers. And more.")
        self.assertEqual(url, self.url("post-222.html"))

    def image_state(self, session):
        session.navigate(self.url("image-page.html"))
        session.wait_for("window.__image !== 'pending'", timeout=10)
        return session.evaluate("window.__image")

    def test_the_invitation_media_block_ends_with_its_own_session(self):
        session = cdp.attach(self.port)
        session.call("Network.enable")
        session.call("Network.setBlockedURLs", {"urls": list(linkedin_page.INVITE_BLOCKED_URLS)})
        self.assertEqual(self.image_state(session), "blocked")
        session.close()
        # A later session on the same tab, like the poster's, loads images again.
        self.assertEqual(self.image_state(self.session), "loaded")

    # --- engagement ---------------------------------------------------------------------------
    ANSWER = "You mention the dedupe key: where do you keep it so it survives a restart, Redis or the database?"

    def stored(self, key):
        return self.session.evaluate(f"localStorage.getItem({key!r})")

    def open_target_from_feed(self, query=""):
        """Feed -> the post menu's copy link -> the post page, as the engage job does."""
        self.use(FEED_URL=self.url("engage-feed.html", query))
        item = linkedin_engage.feed_items(self.session, 10)[0]
        self.session.evaluate("localStorage.clear()")
        link = linkedin_engage.post_link(self.session, item["author"], linkedin_engage.head_of(item["text"]))
        return linkedin_engage.open_post(self.session, link + query)

    def test_feed_items_carry_author_text_ads_and_reaction_state(self):
        self.use(FEED_URL=self.url("engage-feed.html"))
        items = linkedin_engage.feed_items(self.session, 10)
        self.assertEqual([(item["author"], item["promoted"], item["liked"], item["commentable"]) for item in items],
                         [("Dana Reed", False, False, True), ("Ad Corp", True, False, True)])

    def test_the_copy_link_item_leads_to_the_post_page_with_a_stable_key(self):
        url, key = self.open_target_from_feed()
        self.assertIn("engage-target.html", url)
        self.assertTrue(key.startswith("post:"))
        self.assertEqual(linkedin_engage.open_post(self.session, url)[1], key)

    def test_a_comment_on_the_post_page_wakes_the_placeholder_and_is_confirmed(self):
        self.open_target_from_feed()
        self.assertTrue(linkedin_engage.comment_here(self.session, self.ANSWER))
        self.assertEqual(json.loads(self.stored("sent")), [self.ANSWER])

    def test_an_already_mounted_editor_is_used_without_pressing_comment(self):
        self.open_target_from_feed("?mounted")
        self.assertTrue(linkedin_engage.comment_here(self.session, self.ANSWER))
        self.assertEqual(json.loads(self.stored("sent")), [self.ANSWER])

    def test_a_placeholder_that_does_not_focus_by_itself_still_gets_the_comment(self):
        self.open_target_from_feed("?nofocus")
        self.assertTrue(linkedin_engage.comment_here(self.session, self.ANSWER))
        self.assertEqual(json.loads(self.stored("sent")), [self.ANSWER])

    def test_a_dry_run_comment_stops_at_the_send_button_and_clears_the_draft(self):
        self.open_target_from_feed()
        self.assertTrue(linkedin_engage.comment_here(self.session, self.ANSWER, dry_run=True))
        self.assertIsNone(self.stored("sent"))
        self.assertEqual(self.stored("draft"), "")

    def test_a_like_on_the_post_page_is_confirmed_and_a_dry_run_clicks_nothing(self):
        self.open_target_from_feed()
        self.assertTrue(linkedin_engage.like_here(self.session, dry_run=True))
        self.assertEqual(self.session.evaluate("document.getElementById('like').getAttribute('aria-label')"),
                         "Reaction button state: no reaction")
        self.assertTrue(linkedin_engage.like_here(self.session))
        with self.assertRaises(linkedin_engage.EngageError):
            linkedin_engage.like_here(self.session)

    def test_the_owner_name_comes_from_an_own_post_before_the_activity_page(self):
        self.use(ACTIVITY_URL=self.url("engage-target.html"))  # would say Dana Reed
        self.assertEqual(linkedin_engage.owner_name(self.session, self.url("engage-post.html")), "Owner Name")

    def test_the_owner_name_comes_from_the_own_activity_page(self):
        self.use(ACTIVITY_URL=self.url("engage-post.html"))
        self.assertEqual(linkedin_engage.owner_name(self.session), "Owner Name")

    def test_comments_are_read_with_their_urn_author_own_text_and_thread_level(self):
        owner, comments = linkedin_engage.read_comments(self.session, self.url("engage-post.html"))
        self.assertEqual(owner, "Owner Name")
        self.assertEqual([(c["urn"], c["author"], c["reply"]) for c in comments],
                         [("urn:li:comment:(activity:5,1)", "Dana Reed", False),
                          ("urn:li:comment:(activity:5,2)", "Owner Name", True),
                          ("urn:li:comment:(activity:5,3)", "Owner Name", False)])
        self.assertIn("per dependency", comments[0]["text"])
        self.assertNotIn("Nested answer", comments[0]["text"])

    def test_a_reply_goes_under_its_comment_and_an_unsent_one_is_not_confirmed(self):
        linkedin_engage.read_comments(self.session, self.url("engage-post.html"))
        self.assertTrue(linkedin_engage.reply(self.session, "urn:li:comment:(activity:5,1)", self.ANSWER))
        self.assertEqual(self.session.evaluate("window.__sent"), [self.ANSWER])
        linkedin_engage.read_comments(self.session, self.url("engage-post.html", "?stuck"))
        with patch.object(linkedin_engage, "CONFIRM_SECONDS", 2):
            self.assertFalse(linkedin_engage.reply(self.session, "urn:li:comment:(activity:5,1)", self.ANSWER))

    def open_first_chat(self, query=""):
        self.use(MESSAGES_URL=self.url("chats.html", query))
        rows = linkedin_engage.chat_rows(self.session)
        return rows, linkedin_engage.open_chat(self.session, 0, "Dana Reed 🇺🇦")

    def test_conversations_are_listed_unopened_and_read_with_who_wrote_what(self):
        self.use(MESSAGES_URL=self.url("chats.html"))
        rows = linkedin_engage.chat_rows(self.session)
        self.assertEqual(rows, [{"name": "Dana Reed 🇺🇦", "own": False, "unread": True},
                                {"name": "Kim Lee", "own": True, "unread": False},
                                {"name": "Youssef Ali", "own": False, "unread": False}])
        self.assertEqual(self.session.evaluate("location.hash"), "")
        chat = linkedin_engage.open_chat(self.session, 0, "Dana Reed 🇺🇦")
        self.assertTrue(chat["url"].endswith("#0"))
        self.assertEqual(chat["messages"], [
            {"urn": "u1", "own": True, "text": "Hi Dana, I decided to add you 🙂", "attached": False},
            {"urn": "u2", "own": False, "text": "No roles now", "attached": False}])
        self.assertEqual(linkedin_engage.open_chat(self.session, 2, "Youssef Ali")["messages"][1:], [
            {"urn": "y2", "own": False, "text": "", "attached": True},
            {"urn": "y3", "own": False, "text": "Nice to meet you", "attached": True}])
        with self.assertRaisesRegex(linkedin_engage.EngageError, "has changed"):
            linkedin_engage.open_chat(self.session, 1, "Dana Reed 🇺🇦")
        self.use(MESSAGES_URL=self.url("chats.html", "?empty"))
        with self.assertRaisesRegex(linkedin_engage.EngageError, "no conversations"):
            linkedin_engage.chat_rows(self.session)

    def test_an_opened_conversation_can_be_marked_unread_again(self):
        self.open_first_chat()
        self.assertFalse(linkedin_engage._chat_row(self.session, 0)["unread"])
        with patch.object(linkedin_engage, "MENU_OPEN_SECONDS", 1):
            self.assertFalse(linkedin_engage.mark_unread(self.session, "Kim Lee"))
        self.assertFalse(linkedin_engage._chat_row(self.session, 0)["unread"])
        self.assertTrue(linkedin_engage.mark_unread(self.session, "Dana Reed 🇺🇦"))
        self.assertTrue(linkedin_engage._chat_row(self.session, 0)["unread"])
        self.open_first_chat("?nomenu")
        with patch.object(linkedin_engage, "MENU_OPEN_SECONDS", 1):
            self.assertFalse(linkedin_engage.mark_unread(self.session, "Dana Reed 🇺🇦"))

    def test_a_conversation_whose_messages_do_not_load_can_still_be_marked_unread(self):
        with patch.object(linkedin_engage, "CHAT_OPEN_SECONDS", 1), \
                self.assertRaisesRegex(linkedin_engage.EngageError, "did not open"):
            self.open_first_chat("?late")
        self.assertTrue(linkedin_engage.mark_unread(self.session, "Dana Reed 🇺🇦"))
        self.assertTrue(linkedin_engage._chat_row(self.session, 0)["unread"])

    def test_a_message_is_sent_only_under_the_message_it_answers_and_confirmed(self):
        text = "Thanks for your reply! Let's stay in touch 🙂"
        _, chat = self.open_first_chat()
        with self.assertRaisesRegex(linkedin_engage.EngageError, "gone on"):
            linkedin_engage.answer_chat(self.session, chat["url"], "u1", text)
        self.assertTrue(linkedin_engage.answer_chat(self.session, chat["url"], "u2", text, dry_run=True))
        self.assertEqual(self.session.evaluate("document.querySelector('.msg-form__contenteditable').innerText.trim()"), "")
        self.assertEqual(self.session.evaluate("window.__sent"), [])
        pressed = []
        self.assertTrue(linkedin_engage.answer_chat(self.session, chat["url"], "u2", text, on_send=lambda: pressed.append(1)))
        self.assertEqual((self.session.evaluate("window.__sent"), pressed), ([text], [1]))
        _, chat = self.open_first_chat("?draft")
        with self.assertRaisesRegex(linkedin_engage.EngageError, "unsent draft"):
            linkedin_engage.answer_chat(self.session, chat["url"], "u2", text)
        _, chat = self.open_first_chat("?nosend")
        with self.assertRaisesRegex(linkedin_engage.EngageError, "send button"):
            linkedin_engage.answer_chat(self.session, chat["url"], "u2", text)
        self.assertEqual(self.session.evaluate("document.querySelector('.msg-form__contenteditable').innerText.trim()"), "")
        _, chat = self.open_first_chat("?stuck")
        with patch.object(linkedin_engage, "CONFIRM_SECONDS", 1):
            self.assertFalse(linkedin_engage.answer_chat(self.session, chat["url"], "u2", text))

    def test_a_text_left_from_a_broken_attempt_is_replaced_not_doubled(self):
        text = "Thanks for your reply! Let's stay in touch 🙂"
        _, chat = self.open_first_chat("?mine")
        self.assertTrue(linkedin_engage.answer_chat(self.session, chat["url"], "u2", text))
        self.assertEqual(self.session.evaluate("window.__sent"), [text])

    def test_a_file_goes_with_the_message_only_once_it_is_attached(self):
        file = str(self.pages / "image.jpg")
        _, chat = self.open_first_chat()
        self.assertTrue(linkedin_engage.answer_chat(self.session, chat["url"], "u2", "Here is my CV", file=file, dry_run=True))
        self.assertEqual(self.session.evaluate("document.querySelector('.msg-form__attachment-list').innerText"), "")
        self.assertTrue(linkedin_engage.answer_chat(self.session, chat["url"], "u2", "Here is my CV", file=file))
        self.assertEqual(self.session.evaluate("window.__sent"), ["Here is my CV + image.jpg"])
        _, chat = self.open_first_chat("?blur")
        with self.assertRaisesRegex(linkedin_engage.EngageError, "send button"):
            linkedin_engage.answer_chat(self.session, chat["url"], "u2", "Here is my CV", file=file)
        self.assertEqual(self.session.evaluate("window.__sent"), [])
        _, chat = self.open_first_chat("?slow")
        with patch.object(linkedin_engage, "FILE_UPLOAD_SECONDS", 1), \
                self.assertRaisesRegex(linkedin_engage.EngageError, "not attached"):
            linkedin_engage.answer_chat(self.session, chat["url"], "u2", "Here is my CV", file=file)
        self.assertEqual(self.session.evaluate("window.__sent"), [])

    # --- invitations --------------------------------------------------------------------------
    def test_search_cards_are_read_from_invite_links(self):
        self.session.navigate(self.url("search.html"))
        cards = scout_linkedin.cards(self.session)
        # A duplicate invite link to the same person stays inside that person's card.
        self.assertEqual([card["slug"] for card in cards], ["example-person", "twice-linked", "twice-linked", "alpha-person"])
        self.assertIn("Technical recruiter", cards[1]["text"])
        self.assertNotIn("Example Person", cards[1]["text"])
        # The section holds Alpha's card and Beta's bare invite link: one degree only, two people.
        # Beta has no card of its own and must not borrow Alpha's; Alpha's text stops below the section.
        alpha = [card for card in cards if card["slug"] == "alpha-person"]
        self.assertEqual(len(alpha), 1)
        self.assertNotIn("Beta Person", alpha[0]["text"])
        self.assertNotIn("beta-person", [card["slug"] for card in cards])
        self.assertIn("IT Recruiter at Example Staffing", cards[0]["text"])
        # The short card's own text has no degree, and the list around it holds two people.
        self.assertNotIn("Other Person", cards[0]["text"])

    def test_cards_with_a_connect_button_take_the_slug_from_the_link_around_the_card(self):
        self.use(SEARCH_URL=self.url("search-buttons.html", "?q={keywords}&page={page}"))
        with patch.object(scout_linkedin.time, "sleep"):
            self.assertTrue(scout_linkedin.open_search(self.session, "IT recruiter"))
        cards = scout_linkedin.cards(self.session)
        self.assertEqual([card["slug"] for card in cards], ["gamma-person", "epsilon-person"])
        self.assertIn("IT Recruiter at Example Staffing", cards[0]["text"])
        self.assertNotIn("Delta Person", cards[0]["text"] + cards[1]["text"])
        self.assertIn("Lastline Staffing", cards[1]["text"])

    def test_an_invitation_with_a_note_is_typed_and_sent(self):
        self.use(PRELOAD_URL=self.url("invite.html", "?vanityName={vanity}"))
        self.assertEqual(scout_linkedin.invite(self.session, "example-person", "Hi Example, glad to connect."), "sent")
        self.assertEqual(self.result(), {"note": "Hi Example, glad to connect."})

    def test_an_invitation_without_a_note_is_sent(self):
        self.use(PRELOAD_URL=self.url("invite.html", "?vanityName={vanity}"))
        self.assertEqual(scout_linkedin.invite(self.session, "example-person"), "sent")
        self.assertEqual(self.result(), {"note": ""})

    def test_a_limit_window_and_a_dialog_that_stays_are_not_sent(self):
        self.use(PRELOAD_URL=self.url("invite.html", "?mode=limit&vanityName={vanity}"))
        self.assertEqual(scout_linkedin.invite(self.session, "example-person"), "limit_reached")
        self.use(PRELOAD_URL=self.url("invite.html", "?mode=stays&vanityName={vanity}"))
        self.assertEqual(scout_linkedin.invite(self.session, "example-person"), "unconfirmed")

    def test_a_page_without_the_dialog_is_no_dialog(self):
        self.use(PRELOAD_URL=self.url("metrics.html", "?vanityName={vanity}"))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(scout_linkedin.invite(self.session, "example-person"), "no_dialog")


if __name__ == "__main__":
    unittest.main()
