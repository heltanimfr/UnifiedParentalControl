"""Login of the page: user + password (AUTH_USER / AUTH_PASSWORD), session until midnight."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from pchome_agent.api import Ctx, make_handler, serve
from pchome_agent.auth import PasswordAuth, TooManyAttempts
from pchome_agent.store.db import Store

TZ = ZoneInfo("Europe/Paris")
PW = "correct horse battery"
T0 = datetime(2026, 11, 15, 10, 0, tzinfo=TZ).timestamp()


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def make(store=None, t=T0):
    clock = Clock(t)
    return PasswordAuth("parent", PW, "Europe/Paris", store or Store(":memory:"), clock=clock), clock


def test_login_ok_gives_a_session_until_midnight():
    a, clock = make()
    value, max_age = a.login("Parent", PW, "1.2.3.4")          # login not case sensitive
    assert a.valid(value)
    assert max_age == 14 * 3600                                         # 10:00 -> midnight
    clock.t += 14 * 3600 + 1
    assert not a.valid(value)                                           # tomorrow: log in again
    assert any("connexion de parent" in e["message"] for e in a.store.events())


def test_wrong_password_and_tampered_cookie_refused():
    a, _ = make()
    with pytest.raises(ValueError):
        a.login("parent", "wrong", "1.2.3.4")                        # wrong password
    with pytest.raises(ValueError):
        a.login("intrus", PW, "1.2.3.4")
    value, _ = a.login("parent", PW, "1.2.3.4")
    user, exp, sig = value.rsplit(".", 2)
    assert not a.valid(f"{user}.{int(exp) + 86400}.{sig}")              # longer session forged
    assert not a.valid("garbage") and not a.valid(None)
    assert any("connexion refusée" in e["message"] for e in a.store.events())


def test_too_many_attempts_blocked_then_released():
    a, clock = make()
    for _ in range(5):
        with pytest.raises(ValueError):
            a.login("parent", "0000", "6.6.6.6")
    with pytest.raises(TooManyAttempts):
        a.login("parent", PW, "6.6.6.6")                        # even the right one
    a.login("parent", PW, "7.7.7.7")                            # other address not blocked
    clock.t += 901
    a.login("parent", PW, "6.6.6.6")


def test_session_secret_survives_restart():
    store = Store(":memory:")
    a, _ = make(store)
    value, _ = a.login("parent", PW, "1.1.1.1")
    b, _ = make(store)
    assert b.valid(value)


class Col:
    last_ok_ts = 4102444800.0     # far future: never stale
    last_error = None
    client = type("C", (), {"last_latency_s": 0.1})()


def _server(auth):
    h = serve("127.0.0.1", 0, make_handler(Store(":memory:"), Col(), None, 10, Ctx(), auth=auth))
    threading.Thread(target=h.serve_forever, daemon=True).start()
    return h, f"http://127.0.0.1:{h.server_port}"


def req(base, method, path, body=None, cookie=None):
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    r = urllib.request.Request(base + path, method=method, headers=headers,
                               data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(r) as x:
            return x.status, json.loads(x.read()), x.headers.get("Set-Cookie")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read()), None


def test_api_protected_by_the_login():
    a, _ = make()
    h, base = _server(a)
    try:
        assert req(base, "GET", "/api/health")[0] == 200                     # monitoring stays open
        assert req(base, "GET", "/api/devices")[0] == 401
        assert req(base, "GET", "/api/session")[1]["logged_in"] is False
        assert req(base, "POST", "/api/login", {"user": "parent", "password": "x"})[0] == 401
        code, body, setc = req(base, "POST", "/api/login", {"user": "parent", "password": PW})
        assert code == 200 and "HttpOnly" in setc and "SameSite=Strict" in setc
        cookie = setc.split(";")[0]
        assert req(base, "GET", "/api/devices", cookie=cookie)[0] == 200
        assert req(base, "GET", "/api/session", cookie=cookie)[1]["logged_in"] is True
        assert "Max-Age=0" in req(base, "POST", "/api/logout", {}, cookie=cookie)[2]
    finally:
        h.shutdown()


def test_no_login_configured_keeps_the_page_open():
    h, base = _server(None)
    try:
        assert req(base, "GET", "/api/devices")[0] == 200
        assert req(base, "GET", "/api/session")[1]["auth_required"] is False
    finally:
        h.shutdown()


def test_non_ascii_credentials_and_cookie_are_refused_not_crashed():
    a, _ = make()
    with pytest.raises(ValueError):
        a.login("émilio", "mot de passe é", "1.2.3.4")
    assert a.valid("p\xe9.1.\xe9") is False
    a2 = PasswordAuth("parent", "pässwörd", "Europe/Paris", Store(":memory:"), clock=Clock(T0))
    value, _ = a2.login("parent", "pässwörd", "1.2.3.4")
    assert a2.valid(value)


def test_login_needs_the_exact_password():
    a, _ = make()
    for i, bad in enumerate(("", PW.upper(), PW[:-1], PW + "x", "15112026")):    # last: old date password
        with pytest.raises(ValueError):
            a.login("parent", bad, f"9.9.9.{i}")


def test_config_login_needs_a_password():
    from pchome_agent.config import Config
    assert Config.from_env({"AUTH_USER": "p", "AUTH_PASSWORD": "x"}).auth_password == "x"
    assert Config.from_env({"AUTH_USER": "p"}).auth_password is None


def test_health_is_503_when_the_last_box_read_is_too_old():
    import time
    col = Col()
    h = serve("127.0.0.1", 0, make_handler(Store(":memory:"), col, None, 10, Ctx()))
    threading.Thread(target=h.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{h.server_port}"
    try:
        col.last_ok_ts = time.time() - 5
        assert req(base, "GET", "/api/health")[0] == 200
        col.last_ok_ts = time.time() - 3 * 10 - 60
        code, body, _ = req(base, "GET", "/api/health")
        assert code == 503 and body["ok"] is False
        col.last_ok_ts = None
        col.started_ts = time.time() - 3600                 # never read the box since start
        assert req(base, "GET", "/api/health")[0] == 503
    finally:
        h.shutdown()


def test_changing_the_password_invalidates_sessions():
    store = Store(":memory:")
    a, _ = make(store)
    value, _ = a.login("parent", PW, "1.1.1.1")
    b = PasswordAuth("parent", PW + "2", "Europe/Paris", store, clock=Clock(T0))
    assert not b.valid(value)


def test_no_login_without_user_nor_password():
    from pchome_agent.config import Config
    assert Config.from_env({}).auth_user is None and Config.from_env({}).auth_password is None


def test_without_password_the_password_is_the_date_of_the_day():
    # mode kept on the NAS (AUTH_USER=parent, no AUTH_PASSWORD): password = DDMMYYYY, local time
    clock = Clock(T0)                                                   # 2026-11-15 10:00 Paris
    a = PasswordAuth("parent", None, "Europe/Paris", Store(":memory:"), clock=clock)
    assert a.daily
    with pytest.raises(ValueError):
        a.login("parent", "14112026", "5.5.5.1")                        # yesterday's date
    value, max_age = a.login("Parent", " 15112026 ", "5.5.5.2")         # spaces ignored
    assert a.valid(value) and max_age == 14 * 3600
    clock.t += 14 * 3600 + 1
    assert not a.valid(value)
    with pytest.raises(ValueError):
        a.login("parent", "15112026", "5.5.5.3")                        # next day: new password
    a.login("parent", "16112026", "5.5.5.4")
