"""The adapter's test doubles: a fake bizhub Web Connection and a fake School OS host, both real HTTP servers on the
loopback, so the adapter runs its own code paths (urllib, cookies, sessions) against them."""

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from xml.sax.saxutils import escape


class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def _start(handler):
    server = _Server(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    return server


class FakePrinter:
    """A bizhub's Web Connection: admin login with one session at a time, the token, the user list in ranges of 50,
    logout. `users`: [{"no", "name", "email", "type", "counters": {list: {type: count}} or None (no counter block)}]."""

    def __init__(self, model, users, password="minta-jelszo"):
        self.model = model
        self.users = users
        self.password = password
        self.logins = 0
        self.logouts = 0
        self.busy = False          # someone else is logged in as administrator
        self.session = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, body, kind="text/xml", cookie=None):
                data = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                if cookie:
                    self.send_header("Set-Cookie", cookie)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/wcd/top.xml":
                    return self._send("<MFP><ProductName>%s</ProductName></MFP>" % escape(fake.model))
                if path == "/wcd/index.html":
                    return self._send("<html></html>", "text/html", "ID=s%d; Path=/" % (fake.logins + 1))
                if path == "/wcd/api/AppReqGetCustomData/_A-00-00001":
                    return self._send(json.dumps({"MFP": {"Token": "tok-%s" % fake.session}}), "application/json")
                if path == "/wcd/a_user.xml":
                    return self._send(fake.page())
                self.send_error(404)

            def do_POST(self):
                fields = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()))
                path = self.path.split("?")[0]
                if path == "/wcd/login.cgi":
                    if fields.get("password") != fake.password or fake.busy or fake.session is not None:
                        return self._send("<html>login</html>", "text/html")
                    fake.logins += 1
                    fake.session = fake.logins
                    return self._send("<html>a_system_counter.xml</html>", "text/html")
                if path == "/wcd/a_user.cgi" and fields.get("h_token") == "tok-%s" % fake.session:
                    if fields.get("func") == "PSL_ACO_LGO":
                        fake.logouts += 1
                        fake.session = None
                    elif fields.get("func") == "PSL_AA_USR_CNT":
                        fake.range = (int(fields["H_SRT"]), int(fields["H_END"]))
                    return self._send("<html></html>", "text/html")
                self.send_error(403)

        self.range = (1, 50)
        self.server = _start(Handler)
        self.address = "127.0.0.1:%d" % self.server.server_address[1]

    def page(self):
        start, end = self.range
        rows = [u for i, u in enumerate(self.users, 1) if start <= i <= end]
        out = ["<MFP><UserList>"]
        for u in rows:
            out.append("<AuthUserSetting><AuthNo>%s</AuthNo><UserType>%s</UserType><UserName>%s</UserName><Address>%s</Address>"
                       "<CardAuthData>NoExist</CardAuthData></AuthUserSetting>"
                       % (u["no"], u.get("type", "User"), escape(u["name"]), escape(u.get("email", ""))))
        for u in rows:
            if u.get("counters") is None:
                continue
            lists = "".join("<%s>%s</%s>" % (lst, "".join("<Counter><Type>%s</Type><Count>%d</Count></Counter>" % (t, c)
                                                         for t, c in types.items()), lst)
                            for lst, types in u["counters"].items())
            out.append("<AuthCounter><AuthNo>%s</AuthNo>%s</AuthCounter>" % (u["no"], lists))
        out.append("</UserList></MFP>")
        return "".join(out)

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


class FakeHost:
    """School OS: the core.print_counters HTTPS endpoint (the integration envelope; a message id seen before is a duplicate)
    and the legacy endpoint. `script`: answers to give, in order, before the normal one: ("http", status, body,
    retry_after) | ("outcome", outcome, reason) | ("drop",) = take the message, then close without an answer (the
    acknowledgement is lost) | ("ack", id) = take it, and acknowledge another id | ("redirect", url) = 307 to url."""

    def __init__(self, token="minta-sos-token", legacy_token="minta-regi-token"):
        self.token = token
        self.legacy_token = legacy_token
        self.script = []
        self.seen = []            # every message id taken, in order
        self.stored = {}          # id -> message
        self.requests = []        # (path, headers, body)
        self.legacy = []          # the legacy payloads taken
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _json(self, status, body, retry_after=None):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                if retry_after is not None:
                    self.send_header("Retry-After", str(retry_after))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.requests.append((self.path, dict(self.headers), raw))
                body = json.loads(raw.decode())
                if self.path == "/api/nyomtatok/szamlalok":
                    if self.headers.get("X-Digiszter-Token") != fake.legacy_token:
                        return self._json(403, {"error": "Tiltott."})
                    fake.legacy.append(body)
                    return self._json(200, {"stored": len(body["felhasznalok"]), "paired": 0})
                if not self.path.startswith("/api/integration/v1/core.print_counters/"):
                    return self._json(404, {"error": "Nincs ilyen integrációs végpont."})
                if self.headers.get("X-Integration-Token") != fake.token:
                    return self._json(403, {"error": "Érvénytelen azonosító."})
                step = fake.script.pop(0) if fake.script else None
                if step and step[0] == "http":
                    return self._json(step[1], step[2], step[3])
                if step and step[0] == "redirect":
                    self.send_response(307)
                    self.send_header("Location", step[1] + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                results = []
                for msg in body["messages"]:
                    if step and step[0] == "outcome":
                        results.append({"id": msg["id"], "outcome": step[1], "reason": step[2]})
                        continue
                    outcome = "duplicate" if msg["id"] in fake.stored else "accepted"
                    fake.stored[msg["id"]] = msg
                    fake.seen.append(msg["id"])
                    results.append({"id": step[1] if step and step[0] == "ack" else msg["id"], "outcome": outcome})
                if step and step[0] == "drop":
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                return self._json(200, {"version": "1.0", "results": results})

        self.server = _start(Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
