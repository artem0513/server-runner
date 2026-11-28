from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import compare_digest, token_urlsafe
from urllib.parse import parse_qs

from runner.scout.scout_store import BATCH_LIMIT, Candidate, ScoutStore


DEMO_PROFILE_ROOT = "https://www.linkedin.com/in/recruiter-scout-demo-"


def demo_candidates() -> list[Candidate]:
    return [
        Candidate(f"{DEMO_PROFILE_ROOT}{number}", f"Demo recruiter {number}", "Example Hiring",
                  "Technical Recruiter", "Example City", "https://example.org/fictional-opening",
                  "Synthetic match for a backend engineering role")
        for number in range(1, BATCH_LIMIT + 3)
    ]


def serve_demo(store: ScoutStore, port: int) -> None:
    token = token_urlsafe()

    class DemoHandler(BaseHTTPRequestHandler):
        def local_request(self):
            if self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}":
                return True
            self.send_error(HTTPStatus.FORBIDDEN)
            return False

        def do_GET(self):
            if not self.local_request():
                return
            if self.path != "/":
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            cards = []
            for row in store.records():
                if not row["profile_url"].startswith(DEMO_PROFILE_ROOT):
                    continue
                label = escape(row["name"])
                path = escape(row["profile_url"], quote=True)
                action = '<span class="done">Invitation simulated</span>'
                if row["status"] == "prepared":
                    action = f'''<form action="/connect" method="post">
                      <input type="hidden" name="token" value="{token}">
                      <input type="hidden" name="profile" value="{path}">
                      <button type="submit" aria-label="Connect with {label}">Connect</button>
                    </form>'''
                cards.append(f"<li><strong>{label}</strong>{action}</li>")
            body = ("""<!doctype html><html lang="en"><meta charset="utf-8">
              <meta name="viewport" content="width=device-width, initial-scale=1">
              <title>server-runner scout demo</title><style>
              body { font: 16px system-ui; max-width: 42rem; margin: 3rem auto; padding: 0 1rem;
                     color: #18202c; background: #f5f7fa; }
              ul { padding: 0; } li { list-style: none; background: white; padding: .8rem 1rem;
                     border: 1px solid #dce3ee; margin: .4rem 0; display: flex;
                     justify-content: space-between; align-items: center; gap: .5rem; }
              button { color: white; background: #1d4787; border: 0;
                       padding: .45rem .85rem; border-radius: .25rem; cursor: pointer; }
              .done { color: #32523c; }
              </style><h1>server-runner scout demo</h1>
              <p>Connect records a simulated invitation for a synthetic profile in the local database.</p>"""
                    + ("<ul>" + "".join(cards) + "</ul>" if cards else "<p>Run demo-seed to add test profiles.</p>")
                    + "</html>").encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if not self.local_request():
                return
            if self.path != "/connect":
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 4096:
                    raise ValueError("Invalid form length")
                fields = parse_qs(self.rfile.read(length).decode("utf-8"), max_num_fields=2)
                supplied_token = fields.get("token", [""])[0]
                profile = fields.get("profile", [""])[0]
                if not supplied_token.isascii() or not compare_digest(supplied_token, token):
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                if not profile.startswith(DEMO_PROFILE_ROOT):
                    raise ValueError("Expected a synthetic profile")
                store.simulate_invite(profile)
            except ValueError:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", port), DemoHandler) as server:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()
