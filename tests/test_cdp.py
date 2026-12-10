"""The shared Chrome DevTools client used by the invitations and the poster."""

import base64
import io
import json
import socket
import struct
import sys
import threading
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runner.browser import cdp  # noqa: E402
from runner.scout import scout_linkedin  # noqa: E402

TEXT, CLOSE, PING, PONG = 1, 8, 9, 10


def server_frame(payload: bytes, opcode: int = TEXT) -> bytes:
    """An unmasked frame as a server sends it."""
    length = len(payload)
    if length < 126:
        header = bytes([0x80 | opcode, length])
    elif length < 65536:
        header = bytes([0x80 | opcode, 126]) + struct.pack(">H", length)
    else:
        header = bytes([0x80 | opcode, 127]) + struct.pack(">Q", length)
    return header + payload


def read_client_frame(conn: socket.socket) -> tuple[int, bytes]:
    """Read one masked client frame and unmask it."""
    def exact(count):
        data = b""
        while len(data) < count:
            data += conn.recv(count - len(data))
        return data
    first, second = exact(2)
    length = second & 0x7F
    if length == 126:
        length = struct.unpack(">H", exact(2))[0]
    elif length == 127:
        length = struct.unpack(">Q", exact(8))[0]
    mask = exact(4)
    payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(exact(length)))
    return first & 0x0F, payload


class LoopbackBrowser:
    """A one-connection WebSocket peer that answers the handshake, then runs a script."""

    def __init__(self, script):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.script = script
        self.received = []
        self.error = None
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        try:
            conn, _ = self.listener.accept()
            with conn:
                request = b""
                while b"\r\n\r\n" not in request:
                    request += conn.recv(4096)
                self.request = request.decode()
                conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
                self.script(conn, self)
        except Exception as error:  # noqa: BLE001 - surfaced through self.error in the test
            self.error = error
        finally:
            self.listener.close()

    def url(self):
        return f"ws://127.0.0.1:{self.port}/devtools/page/TEST"


class FakeSocket:
    """Stands in for WebSocket inside Session: replies come from a list."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []

    def send(self, message):
        self.sent.append(json.loads(message))

    def receive(self):
        reply = self.replies.pop(0)
        return json.dumps(reply(self.sent[-1]) if callable(reply) else reply)

    def close(self):
        self.closed = True


def session_with(replies) -> cdp.Session:
    session = cdp.Session.__new__(cdp.Session)
    session.ws = FakeSocket(replies)
    session._next_id = 0
    return session


def answer(result):
    return lambda request: {"id": request["id"], "result": result}


class WireTest(unittest.TestCase):
    def test_a_call_over_a_real_socket_skips_events_answers_pings_and_returns_its_result(self):
        def script(conn, peer):
            opcode, payload = read_client_frame(conn)
            peer.received.append((opcode, json.loads(payload)))
            request_id = json.loads(payload)["id"]
            conn.sendall(server_frame(b"keepalive", PING))
            peer.received.append(read_client_frame(conn))
            conn.sendall(server_frame(json.dumps({"method": "Page.loadEventFired", "params": {}}).encode()))
            conn.sendall(server_frame(json.dumps({"id": request_id + 1, "result": {"value": "other"}}).encode()))
            long_value = "x" * 70000
            body = {"id": request_id, "result": {"result": {"value": long_value}}}
            conn.sendall(server_frame(json.dumps(body).encode()))
            peer.received.append(read_client_frame(conn))

        browser = LoopbackBrowser(script)
        session = cdp.Session(browser.url(), timeout=10)
        value = session.evaluate("document.title")
        session.close()
        browser.thread.join(5)
        self.assertIsNone(browser.error)
        self.assertIn("GET /devtools/page/TEST HTTP/1.1", browser.request)
        self.assertIn("Sec-WebSocket-Version: 13", browser.request)
        # Chrome runs without --remote-allow-origins: a handshake with an Origin header would be refused.
        self.assertNotIn("origin:", browser.request.lower())
        self.assertEqual(value, "x" * 70000)
        opcode, request = browser.received[0]
        self.assertEqual(opcode, TEXT)
        self.assertEqual(request["method"], "Runtime.evaluate")
        self.assertEqual(request["params"]["expression"], "document.title")
        self.assertTrue(request["params"]["returnByValue"])
        self.assertEqual(browser.received[1], (PONG, b"keepalive"))
        self.assertEqual(browser.received[2][0], CLOSE)

    def test_a_rejected_handshake_raises_browser_error(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)

        def reject():
            conn, _ = listener.accept()
            with conn:
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            listener.close()

        threading.Thread(target=reject, daemon=True).start()
        with self.assertRaisesRegex(cdp.BrowserError, "handshake rejected"):
            cdp.WebSocket(f"ws://127.0.0.1:{listener.getsockname()[1]}/x", timeout=5)

    def test_a_close_frame_from_the_browser_raises_browser_error(self):
        def script(conn, peer):
            read_client_frame(conn)
            conn.sendall(server_frame(b"", CLOSE))

        browser = LoopbackBrowser(script)
        session = cdp.Session(browser.url(), timeout=10)
        with self.assertRaisesRegex(cdp.BrowserError, "closed the connection"):
            session.call("Page.enable")
        browser.thread.join(5)

    def test_only_plain_websocket_urls_are_accepted(self):
        with self.assertRaises(ValueError):
            cdp.WebSocket("wss://127.0.0.1:9222/x")


class SessionTest(unittest.TestCase):
    def test_call_numbers_requests_and_reports_protocol_errors_with_the_method(self):
        session = session_with([answer({"ok": 1}),
                                lambda request: {"id": request["id"], "error": {"message": "No node"}}])
        self.assertEqual(session.call("DOM.enable"), {"ok": 1})
        with self.assertRaisesRegex(cdp.BrowserError, r"^DOM\.getBoxModel: No node$"):
            session.call("DOM.getBoxModel", {"nodeId": 7})
        self.assertEqual([request["id"] for request in session.ws.sent], [1, 2])
        self.assertEqual(session.ws.sent[1]["params"], {"nodeId": 7})

    def test_call_times_out_when_only_other_messages_arrive(self):
        session = session_with([{"method": "Network.event"}] * 3)
        clock = iter([0.0, 0.0, 1.0, 999.0])
        with patch.object(cdp.time, "monotonic", lambda: next(clock)):
            with self.assertRaisesRegex(cdp.BrowserError, r"^Page\.navigate: timed out$"):
                session.call("Page.navigate", timeout=5)

    def test_evaluate_returns_the_value_or_raises_the_page_exception(self):
        session = session_with([answer({"result": {"value": 2}}),
                                answer({"exceptionDetails": {"exception": {"description": "ReferenceError: x"}}}),
                                answer({"exceptionDetails": {"text": "Uncaught"}})])
        self.assertEqual(session.evaluate("1 + 1"), 2)
        with self.assertRaisesRegex(cdp.BrowserError, "ReferenceError: x"):
            session.evaluate("x")
        with self.assertRaisesRegex(cdp.BrowserError, "Uncaught"):
            session.evaluate("throw 1")
        self.assertTrue(session.ws.sent[0]["params"]["userGesture"])

    def test_wait_for_ignores_page_errors_until_the_condition_holds(self):
        session = session_with([answer({"exceptionDetails": {"text": "not yet"}}),
                                answer({"result": {"value": False}}),
                                answer({"result": {"value": True}})])
        with patch.object(cdp.time, "sleep") as sleep:
            self.assertTrue(session.wait_for("ready()", timeout=30, interval=0.25))
        self.assertEqual([call.args for call in sleep.call_args_list], [(0.25,), (0.25,)])

    def test_wait_for_gives_up_at_the_deadline(self):
        session = session_with([])
        clock = iter([0.0, 0.0, 2.0, 10.0])
        with patch.object(session, "evaluate", return_value=False) as evaluate, \
                patch.object(cdp.time, "monotonic", lambda: next(clock)), patch.object(cdp.time, "sleep"):
            self.assertFalse(session.wait_for("ready()", timeout=5))
        self.assertEqual(evaluate.call_count, 2)

    def test_navigate_waits_until_the_document_is_complete(self):
        session = session_with([answer({"frameId": "F"}),
                                answer({"result": {"value": "loading"}}),
                                answer({"result": {"value": "complete"}})])
        with patch.object(cdp.time, "sleep"):
            session.navigate("https://example.com/")
        self.assertEqual(session.ws.sent[0], {"id": 1, "method": "Page.navigate", "params": {"url": "https://example.com/"}})
        self.assertEqual(len(session.ws.sent), 3)

    def test_click_dispatches_mouse_events_only_when_the_point_hits_the_element(self):
        covered = session_with([answer({"result": {"value": {"x": 10, "y": 20, "covered": True}}}),
                                answer({}), answer({}), answer({})])
        self.assertTrue(covered.click("document.body"))
        events = [request["params"]["type"] for request in covered.ws.sent[1:]]
        self.assertEqual(events, ["mouseMoved", "mousePressed", "mouseReleased"])
        hidden = session_with([answer({"result": {"value": {"x": 1, "y": 1, "covered": False}}})])
        self.assertFalse(hidden.click("document.body"))
        self.assertEqual(len(hidden.ws.sent), 1)

    def test_click_scrolls_instantly_so_a_smooth_scrolling_page_is_measured_where_it_ends(self):
        session = session_with([answer({"result": {"value": None}})])
        session.click("document.body")
        self.assertIn("behavior: 'instant'", session.ws.sent[0]["params"]["expression"])


DOCUMENT = {"root": {"nodeId": 1, "nodeName": "#document", "children": [
    {"nodeId": 2, "nodeName": "DIV", "children": [
        {"nodeId": 3, "nodeName": "BUTTON", "children": [{"nodeId": 4, "nodeType": 3, "nodeValue": "  Send  without a note "}]},
    ], "shadowRoots": [
        {"nodeId": 5, "nodeName": "#document-fragment", "children": [
            {"nodeId": 6, "nodeName": "TEXTAREA", "children": []},
            {"nodeId": 7, "nodeName": "A", "children": [{"nodeId": 8, "nodeType": 3, "nodeValue": "Connect"}]},
        ]},
    ]},
]}}
BOX = {"model": {"content": [10, 20, 30, 20, 30, 40, 10, 40], "width": 20, "height": 20}}


class InviteHelperTest(unittest.TestCase):
    """Methods only the invitations use; they must keep their protocol calls after the merge."""

    def test_dom_click_text_finds_the_control_through_shadow_roots_and_clicks_its_centre(self):
        session = session_with([answer({}), answer(DOCUMENT), answer(BOX), answer({}), answer({}), answer({})])
        self.assertTrue(session.dom_click_text("connect"))
        methods = [request["method"] for request in session.ws.sent]
        self.assertEqual(methods, ["DOM.enable", "DOM.getDocument", "DOM.getBoxModel"] + ["Input.dispatchMouseEvent"] * 3)
        self.assertEqual(session.ws.sent[1]["params"], {"depth": -1, "pierce": True})
        self.assertEqual(session.ws.sent[2]["params"], {"nodeId": 7})
        press = session.ws.sent[4]["params"]
        self.assertEqual((press["type"], press["x"], press["y"]), ("mousePressed", 20, 30))

    def test_dom_click_text_normalises_whitespace_and_skips_invisible_boxes(self):
        session = session_with([answer({}), answer(DOCUMENT), answer({"model": {**BOX["model"], "width": 0}})])
        self.assertFalse(session.dom_click_text("send without a note"))
        self.assertEqual(session.ws.sent[2]["params"], {"nodeId": 3})
        self.assertEqual(len(session.ws.sent), 3)
        missing = session_with([answer({}), answer(DOCUMENT)])
        self.assertFalse(missing.dom_click_text("Withdraw"))

    def test_find_node_by_name_searches_shadow_roots(self):
        session = session_with([answer({}), answer(DOCUMENT)])
        self.assertEqual(session.find_node_by_name("textarea"), 6)
        absent = session_with([answer({}), answer(DOCUMENT)])
        self.assertIsNone(absent.find_node_by_name("select"))

    def test_set_value_resolves_the_node_and_reports_whether_text_landed(self):
        session = session_with([answer({"object": {"objectId": "obj-1"}}), answer({"result": {"value": 12}})])
        self.assertTrue(session.set_value(6, "Hello there!"))
        call = session.ws.sent[1]
        self.assertEqual(call["method"], "Runtime.callFunctionOn")
        self.assertEqual(call["params"]["objectId"], "obj-1")
        self.assertEqual(call["params"]["arguments"], [{"value": "Hello there!"}])
        empty = session_with([answer({"object": {"objectId": "obj-2"}}), answer({"result": {"value": 0}})])
        self.assertFalse(empty.set_value(6, ""))

    def test_deep_contains_returns_the_page_answer_as_a_boolean(self):
        session = session_with([answer({"result": {"value": True}}), answer({"result": {"value": None}})])
        self.assertIs(session.deep_contains("Invitation sent"), True)
        self.assertIs(session.deep_contains("Invitation sent"), False)
        self.assertIn('"Invitation sent"', session.ws.sent[0]["params"]["expression"])


class PosterHelperTest(unittest.TestCase):
    def test_click_xy_and_insert_text_send_input_events(self):
        session = session_with([answer({})] * 4)
        session.click_xy(5, 6)
        session.insert_text("hello")
        self.assertEqual([request["method"] for request in session.ws.sent],
                         ["Input.dispatchMouseEvent"] * 3 + ["Input.insertText"])
        self.assertEqual(session.ws.sent[-1]["params"], {"text": "hello"})

    def test_set_file_input_points_the_input_at_the_files_or_reports_it_missing(self):
        session = session_with([answer({}), answer({"root": {"nodeId": 1}}), answer({"nodeId": 9}), answer({})])
        session.set_file_input("input[type=file]", ["/tmp/a.jpg"])
        self.assertEqual(session.ws.sent[-1]["params"], {"nodeId": 9, "files": ["/tmp/a.jpg"]})
        missing = session_with([answer({}), answer({"root": {"nodeId": 1}}), answer({"nodeId": 0})])
        with self.assertRaisesRegex(cdp.BrowserError, "File input not found"):
            missing.set_file_input("input[type=file]", ["/tmp/a.jpg"])


class AttachTest(unittest.TestCase):
    def test_an_unreachable_browser_points_at_the_browser_service(self):
        with patch.object(cdp.urllib.request, "urlopen", side_effect=OSError("refused")):
            with self.assertRaisesRegex(cdp.BrowserError, "scout-browser.service"):
                cdp.attach()

    def test_attach_needs_a_page_target(self):
        with patch.object(cdp, "page_targets", return_value=[]):
            with self.assertRaisesRegex(cdp.BrowserError, "no open page"):
                cdp.attach()

    def test_a_failed_health_check_closes_the_session(self):
        session = session_with([answer({"result": {"value": 3}})])
        targets = [{"type": "page", "id": "a", "webSocketDebuggerUrl": "ws://127.0.0.1:1/x"}]
        with patch.object(cdp, "page_targets", return_value=targets), \
                patch.object(cdp, "Session", return_value=session), \
                patch.object(cdp, "_tab_request", side_effect=OSError("refused")):
            with self.assertRaisesRegex(cdp.BrowserError, "not answering"):
                cdp.attach()
        self.assertTrue(session.ws.closed)

    def healthy(self):
        session = session_with([answer({"result": {"value": 2}})])
        session.ws.sock = unittest.mock.Mock()
        return session

    def test_the_first_tab_that_answers_is_used_and_dead_ones_are_closed(self):
        targets = [{"type": "page", "id": "dead", "webSocketDebuggerUrl": "ws://127.0.0.1:1/dead"},
                   {"type": "page", "id": "live", "webSocketDebuggerUrl": "ws://127.0.0.1:1/live"}]
        live = self.healthy()
        requests = []
        with patch.object(cdp, "page_targets", return_value=targets), \
                patch.object(cdp, "_answering", side_effect=lambda page: live if page["id"] == "live" else None), \
                patch.object(cdp, "_tab_request", side_effect=lambda port, path: requests.append(path) or {}), \
                patch.object(cdp.sys, "stderr", io.StringIO()):
            self.assertIs(cdp.attach(), live)
        self.assertEqual(requests, ["close/dead"])

    def test_when_no_tab_answers_a_new_tab_is_opened_before_the_dead_ones_close(self):
        targets = [{"type": "page", "id": "dead", "webSocketDebuggerUrl": "ws://127.0.0.1:1/dead"}]
        fresh = self.healthy()
        requests = []

        def tab_request(port, path):
            requests.append(path)
            return {"id": "new", "webSocketDebuggerUrl": "ws://127.0.0.1:1/new"} if path.startswith("new") else {}
        with patch.object(cdp, "page_targets", return_value=targets), \
                patch.object(cdp, "_answering", side_effect=lambda page: fresh if page["id"] == "new" else None), \
                patch.object(cdp, "_tab_request", side_effect=tab_request), \
                patch.object(cdp.sys, "stderr", io.StringIO()):
            self.assertIs(cdp.attach(), fresh)
        self.assertEqual(requests, ["new?about:blank", "close/dead"])

    def test_a_new_tab_that_does_not_answer_still_lets_the_dead_ones_close(self):
        targets = [{"type": "page", "id": "dead", "webSocketDebuggerUrl": "ws://127.0.0.1:1/dead"}]
        requests = []
        with patch.object(cdp, "page_targets", return_value=targets), \
                patch.object(cdp, "_answering", return_value=None), \
                patch.object(cdp, "_tab_request", side_effect=lambda port, path: requests.append(path) or {"id": "n"}),                 patch.object(cdp.sys, "stderr", io.StringIO()):
            with self.assertRaisesRegex(cdp.BrowserError, "not answering"):
                cdp.attach()
        # Closing them is safe once the new tab exists: Chrome does not exit with a tab left.
        self.assertEqual(requests, ["new?about:blank", "close/dead"])

    def test_the_health_check_is_short_and_a_passing_session_gets_the_normal_timeout(self):
        session = self.healthy()
        with patch.object(cdp, "Session", return_value=session) as make:
            self.assertIs(cdp._answering({"webSocketDebuggerUrl": "ws://127.0.0.1:1/x"}), session)
        self.assertEqual(make.call_args.kwargs["timeout"], cdp.HEALTH_CHECK_SECONDS)
        session.ws.sock.settimeout.assert_called_once_with(cdp.SESSION_TIMEOUT_SECONDS)

    def test_a_tab_that_times_out_is_not_answering(self):
        session = session_with([])
        session.ws.receive = unittest.mock.Mock(side_effect=TimeoutError("timed out"))
        with patch.object(cdp, "Session", return_value=session):
            self.assertIsNone(cdp._answering({"webSocketDebuggerUrl": "ws://127.0.0.1:1/x"}))
        self.assertTrue(session.ws.closed)

    def test_page_targets_keeps_only_pages(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return json.dumps([{"type": "page", "id": "1"}, {"type": "service_worker", "id": "2"}]).encode()

        with patch.object(cdp.urllib.request, "urlopen", return_value=Response()):
            self.assertEqual(cdp.page_targets(), [{"type": "page", "id": "1"}])


class SharedClientTest(unittest.TestCase):
    def test_the_invitations_use_the_shared_client(self):
        self.assertIs(scout_linkedin.cdp, cdp)
        self.assertFalse((Path(__file__).resolve().parents[1] / "runner" / "scout" / "scout_browser.py").exists())


if __name__ == "__main__":
    unittest.main()
