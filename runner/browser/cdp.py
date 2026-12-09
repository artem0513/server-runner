"""Minimal Chrome DevTools Protocol client used to drive the logged-in browser."""

import base64
import json
import os
import socket
import struct
import sys
import time
import urllib.parse
import urllib.request


class BrowserError(RuntimeError):
    pass


class WebSocket:
    def __init__(self, url: str, timeout: float = 180.0):
        if not url.startswith("ws://"):
            raise ValueError("Only ws:// URLs are supported")
        rest = url[len("ws://"):]
        host_port, path = rest.split("/", 1)
        host, _, port = host_port.partition(":")
        self.sock = socket.create_connection((host, int(port or 80)), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buffer = b""
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise BrowserError("WebSocket handshake failed")
            response += chunk
        head, _, remainder = response.partition(b"\r\n\r\n")
        if b"101" not in head.split(b"\r\n")[0]:
            raise BrowserError(f"WebSocket handshake rejected: {head.decode(errors='replace')[:200]}")
        self._buffer = remainder

    def _send_frame(self, payload: bytes, opcode: int = 1) -> None:
        header = bytearray([0x80 | opcode])
        mask = os.urandom(4)
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        header += mask
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _read_exact(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise BrowserError("The browser closed the connection")
            self._buffer += chunk
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    def receive(self) -> str:
        while True:
            first, second = self._read_exact(2)
            opcode = first & 0x0F
            length = second & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8))[0]
            payload = self._read_exact(length) if length else b""
            if opcode == 1:
                return payload.decode()
            if opcode == 8:
                raise BrowserError("The browser closed the connection")
            if opcode == 9:
                self._send_frame(payload, opcode=10)

    def send(self, message: str) -> None:
        self._send_frame(message.encode())

    def close(self) -> None:
        try:
            self._send_frame(b"", opcode=8)
        except OSError:
            pass
        self.sock.close()


DEEP_FN = """
const deepAll = (selector) => {
  const out = [];
  const walk = (root) => {
    if (!root || !root.querySelectorAll) return;
    for (const el of root.querySelectorAll(selector)) out.push(el);
    for (const el of root.querySelectorAll('*')) if (el.shadowRoot) walk(el.shadowRoot);
  };
  walk(document);
  return out;
};
"""


class Session:
    def __init__(self, ws_url: str, timeout: float = 180.0):
        self.ws = WebSocket(ws_url, timeout=timeout)
        self._next_id = 0

    def call(self, method: str, params: dict | None = None, timeout: float = 120.0) -> dict:
        self._next_id += 1
        message_id = self._next_id
        self.ws.send(json.dumps({"id": message_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = json.loads(self.ws.receive())
            if message.get("id") == message_id:
                if "error" in message:
                    raise BrowserError(f"{method}: {message['error'].get('message')}")
                return message.get("result", {})
        raise BrowserError(f"{method}: timed out")

    def evaluate(self, expression: str, *, await_promise: bool = False) -> object:
        result = self.call("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": await_promise,
            "userGesture": True,
        })
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            message = (details.get("exception") or {}).get("description") or details.get("text")
            raise BrowserError(str(message)[:300])
        return result.get("result", {}).get("value")

    def wait_for(self, expression: str, timeout: float = 30.0, interval: float = 0.5) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.evaluate(expression):
                    return True
            except BrowserError:
                pass
            time.sleep(interval)
        return False

    def navigate(self, url: str, timeout: float = 90.0) -> None:
        self.call("Page.navigate", {"url": url}, timeout=timeout)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.evaluate("document.readyState")
            if state == "complete":
                return
            time.sleep(0.5)

    def screenshot(self, path: str) -> None:
        data = self.call("Page.captureScreenshot", {"format": "png"})["data"]
        with open(path, "wb") as handle:
            handle.write(base64.b64decode(data))

    def deep_click(self, selector: str, text: str, *, exact: bool = False) -> bool:
        condition = (
            f"(el.innerText || '').trim() === {json.dumps(text)}"
            if exact else f"/{text}/i.test(el.innerText || '')"
        )
        return self.click("""(() => {
            %s
            const found = deepAll(%s).find(el => %s);
            return found || null;
        })()""" % (DEEP_FN, json.dumps(selector), condition))

    def deep_contains(self, text: str) -> bool:
        return bool(self.evaluate("""(() => {
            %s
            if ((document.body.innerText || '').includes(%s)) return true;
            for (const host of deepAll('*')) {
              if (host.shadowRoot && (host.shadowRoot.textContent || '').includes(%s)) return true;
            }
            return false;
        })()""" % (DEEP_FN, json.dumps(text), json.dumps(text))))

    def dom_click_text(self, text: str, *, node_names: tuple[str, ...] = ("BUTTON", "A")) -> bool:
        """Find a control by its visible text through the DOM domain and click its box."""
        self.call("DOM.enable")
        document = self.call("DOM.getDocument", {"depth": -1, "pierce": True})
        target = self._find_node(document["root"], text, node_names)
        if target is None:
            return False
        model = self.call("DOM.getBoxModel", {"nodeId": target})["model"]
        points = model["content"]
        x = (points[0] + points[2] + points[4] + points[6]) / 4
        y = (points[1] + points[3] + points[5] + points[7]) / 4
        if model["width"] <= 0 or model["height"] <= 0:
            return False
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "none"})
        for event_type in ("mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", {
                "type": event_type, "x": x, "y": y, "button": "left", "clickCount": 1,
            })
        return True

    def _node_text(self, node: dict) -> str:
        parts = []
        if node.get("nodeType") == 3:
            parts.append(node.get("nodeValue", ""))
        for child in node.get("children", []):
            parts.append(self._node_text(child))
        if "contentDocument" in node:
            parts.append(self._node_text(node["contentDocument"]))
        return "".join(parts)

    def _find_node(self, node: dict, text: str, node_names: tuple[str, ...]) -> int | None:
        name = node.get("nodeName", "").upper()
        if name in node_names:
            label = " ".join(self._node_text(node).split())
            if label.strip().lower() == text.strip().lower():
                return node["nodeId"]
        for child in node.get("children", []):
            found = self._find_node(child, text, node_names)
            if found is not None:
                return found
        if "shadowRoots" in node:
            for shadow in node["shadowRoots"]:
                found = self._find_node(shadow, text, node_names)
                if found is not None:
                    return found
        if "contentDocument" in node:
            found = self._find_node(node["contentDocument"], text, node_names)
            if found is not None:
                return found
        return None

    def find_node_by_name(self, node_name: str) -> int | None:
        self.call("DOM.enable")
        document = self.call("DOM.getDocument", {"depth": -1, "pierce": True})
        return self._find_by_name(document["root"], node_name.upper())

    def _find_by_name(self, node: dict, node_name: str) -> int | None:
        if node.get("nodeName", "").upper() == node_name:
            return node["nodeId"]
        for child in node.get("children", []):
            found = self._find_by_name(child, node_name)
            if found is not None:
                return found
        for shadow in node.get("shadowRoots", []):
            found = self._find_by_name(shadow, node_name)
            if found is not None:
                return found
        if "contentDocument" in node:
            found = self._find_by_name(node["contentDocument"], node_name)
            if found is not None:
                return found
        return None

    def set_value(self, node_id: int, value: str) -> bool:
        object_id = self.call("DOM.resolveNode", {"nodeId": node_id})["object"]["objectId"]
        result = self.call("Runtime.callFunctionOn", {
            "objectId": object_id,
            "functionDeclaration": """function (value) {
                const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(this), 'value').set;
                setter.call(this, value);
                this.dispatchEvent(new Event('input', {bubbles: true}));
                this.dispatchEvent(new Event('change', {bubbles: true}));
                return (this.value || '').length;
            }""",
            "arguments": [{"value": value}],
            "returnByValue": True,
        })
        return bool(result.get("result", {}).get("value"))

    def click(self, expression: str) -> bool:
        """Click an element through real mouse input, after proving the point hits that element."""
        point = self.evaluate("""
            (() => {
              const target = (%s);
              if (!target) return null;
              // Instant: a page with smooth scrolling would still be moving when the point is measured.
              target.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
              const rect = target.getBoundingClientRect();
              if (!rect.width || !rect.height) return null;
              const x = rect.x + rect.width / 2;
              const y = rect.y + rect.height / 2;
              const hit = document.elementFromPoint(x, y);
              const covered = !!hit && (hit === target || target.contains(hit));
              return {x: x, y: y, covered: covered};
            })()
        """ % expression)
        if not point or not point.get("covered"):
            return False
        self.call("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": point["x"], "y": point["y"], "button": "none",
        })
        for event_type in ("mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", {
                "type": event_type, "x": point["x"], "y": point["y"],
                "button": "left", "clickCount": 1,
            })
        return True

    def close(self) -> None:
        self.ws.close()


def page_targets(port: int = 9222) -> list[dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=10) as response:
            targets = json.load(response)
    except OSError as error:
        raise BrowserError(
            "The browser is not reachable on the debugging port; check scout-browser.service."
        ) from error
    return [item for item in targets if item.get("type") == "page"]


# A tab whose page crashed (for example when it ran out of JavaScript memory) or hangs never
# answers; a working tab answers the health check within a few seconds even on a busy server.
HEALTH_CHECK_SECONDS = 15
SESSION_TIMEOUT_SECONDS = 180.0
NOT_ANSWERING = "The browser is not answering; restart scout-browser.service and try again."


def _answering(page: dict) -> "Session | None":
    """A session on the tab when it passes the health check, else None (the tab is left as it is)."""
    try:
        session = Session(page["webSocketDebuggerUrl"], timeout=HEALTH_CHECK_SECONDS)
    except (BrowserError, OSError, KeyError, ValueError):
        return None
    try:
        if session.evaluate("1 + 1") == 2:
            session.ws.sock.settimeout(SESSION_TIMEOUT_SECONDS)
            return session
    except (BrowserError, OSError):
        pass
    session.close()
    return None


def _tab_request(port: int, path: str) -> dict:
    request = urllib.request.Request(f"http://127.0.0.1:{port}/json/{path}", method="PUT")
    with urllib.request.urlopen(request, timeout=10) as response:
        body = response.read()
    return json.loads(body) if body.strip().startswith(b"{") else {}


def attach(port: int = 9222) -> Session:
    """A session on the first tab that answers.

    Tabs that do not answer are closed. When none answers, a new tab is opened first (closing the
    last tab would end Chrome) and the dead ones are closed after it, so a crashed page no longer
    blocks every later job until someone restarts the browser.
    """
    pages = page_targets(port)
    if not pages:
        raise BrowserError("The browser has no open page to attach to.")
    dead = []
    session = None
    for page in pages:
        session = _answering(page)
        if session is not None:
            break
        dead.append(page)
    if session is None:
        try:
            fresh = _tab_request(port, "new?about:blank")
        except (OSError, ValueError) as error:
            raise BrowserError(NOT_ANSWERING) from error
        # With the new tab open Chrome survives closing every dead one, whether or not it answers.
        _close_tabs(port, dead)
        session = _answering(fresh)
        if session is None:
            raise BrowserError(NOT_ANSWERING)
        return session
    _close_tabs(port, dead)
    return session


def _close_tabs(port: int, pages: list[dict]) -> None:
    for page in pages:
        try:
            _tab_request(port, f"close/{page['id']}")
            print(f"cdp: asked to close a tab that did not answer: {page.get('url', '')[:60]}",
                  file=sys.stderr, flush=True)
        except (OSError, ValueError, KeyError) as error:
            print(f"cdp: could not close a tab that did not answer: {error}", file=sys.stderr, flush=True)


# --- poster helpers -------------------------------------------------------

def _set_file_input(self, selector: str, paths: list) -> None:
    """Point a file input at local files through the DOM domain."""
    self.call("DOM.enable")
    document = self.call("DOM.getDocument", {"depth": 0})
    node = self.call("DOM.querySelector", {"nodeId": document["root"]["nodeId"], "selector": selector})
    if not node.get("nodeId"):
        raise BrowserError(f"File input not found: {selector}")
    self.call("DOM.setFileInputFiles", {"nodeId": node["nodeId"], "files": list(paths)})


def _click_xy(self, x: float, y: float) -> None:
    self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "none"})
    for kind in ("mousePressed", "mouseReleased"):
        self.call("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1})


def _insert_text(self, text: str) -> None:
    self.call("Input.insertText", {"text": text})


Session.set_file_input = _set_file_input
Session.click_xy = _click_xy
Session.insert_text = _insert_text
