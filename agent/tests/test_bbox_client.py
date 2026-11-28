"""BboxClient against a fake box: session reuse, re-login on 401, read-only."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from pchome_agent.bbox.client import BboxClient, BboxError

HOSTS = (Path(__file__).parent / "fixtures" / "hosts.json").read_bytes()


class FakeBox:
    def __init__(self):
        self.calls = []
        self.puts = []
        self.valid_cookie = None
        self.logins = 0
        box = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, body=b"", cookie=None):
                self.send_response(code)
                if cookie:
                    self.send_header("Set-Cookie", f"BBOX_ID={cookie}; Path=/")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n).decode()
                box.calls.append(("POST", self.path, self.headers.get("Content-Length")))
                if self.path == "/api/v1/login":
                    if "password=secret" not in body:
                        return self._reply(401)
                    box.logins += 1
                    box.valid_cookie = f"s{box.logins}"
                    return self._reply(200, cookie=box.valid_cookie)
                if self.path == "/api/v1/logout":
                    if self.headers.get("Content-Length") is None:
                        return self._reply(411)
                    return self._reply(200)
                return self._reply(404)

            def do_GET(self):
                box.calls.append(("GET", self.path, None))
                if f"BBOX_ID={box.valid_cookie}" not in (self.headers.get("Cookie") or ""):
                    return self._reply(401)
                if self.path == "/api/v1/hosts":
                    return self._reply(200, HOSTS)
                return self._reply(404)

            def do_PUT(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n).decode()
                box.calls.append(("PUT", self.path, None))
                box.puts.append((self.path, self.headers.get("Content-Type"), self.headers.get("ForceData"), body))
                if f"BBOX_ID={box.valid_cookie}" not in (self.headers.get("Cookie") or ""):
                    return self._reply(401)
                return self._reply(200 if self.path == "/api/v1/parentalcontrol/hosts" else 405)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/api/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def box():
    b = FakeBox()
    yield b
    b.close()


def test_session_is_reused(box):
    c = BboxClient(box.url, lambda: "secret")
    assert len(c.hosts()) == 28
    assert len(c.hosts()) == 28
    assert box.logins == 1


def test_relogin_once_when_session_expires(box):
    c = BboxClient(box.url, lambda: "secret")
    c.hosts()
    box.valid_cookie = "expired-on-box-side"
    assert len(c.hosts()) == 28
    assert box.logins == 2


def test_wrong_password_raises(box):
    c = BboxClient(box.url, lambda: "nope")
    with pytest.raises(BboxError):
        c.hosts()


def test_logout_sends_a_body_and_reads_never_write(box):
    c = BboxClient(box.url, lambda: "secret")
    c.hosts()
    c.logout()
    logout = [x for x in box.calls if x[1] == "/api/v1/logout"]
    assert logout and logout[0][2] == "0"
    methods = {(m, p) for m, p, _ in box.calls}
    assert all(m == "GET" or p in ("/api/v1/login", "/api/v1/logout") for m, p in methods)


def test_set_host_control_sends_what_the_box_ui_sends(box):
    c = BboxClient(box.url, lambda: "secret")
    c.set_host_control("AA:BB:CC:00:11:22", True)
    box.valid_cookie = "expired"                        # re-login on 401 for writes too
    c.set_host_control("aa:bb:cc:00:11:22", False)
    path, ctype, force, body = box.puts[0]
    assert path == "/api/v1/parentalcontrol/hosts"
    assert ctype == "application/x-www-form-urlencoded"
    assert body == "enable=1&macaddress=AA%3ABB%3ACC%3A00%3A11%3A22" and force == body
    assert box.puts[-1][3].startswith("enable=0&") and box.logins == 2
