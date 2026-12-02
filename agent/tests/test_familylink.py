"""Family Link, reading (0.22; writes since 0.23, see test_familylink_write.py): client (simulated Google answers), parsing of the state applied
today, expired session without a loop of calls, settings (the key never goes back to the page),
the Family Link equipment and the schema migration. All names and ids are made up."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from pchome_agent import familylink as fl
from pchome_agent import runtime as rt
from pchome_agent.api import Ctx
from pchome_agent.config import Config
from pchome_agent.familylink import (FamilyLinkClient, FamilyLinkError, FamilyLinkManager, parse_applied,
                                     parse_devices, parse_members, pick_cookies, sapisidhash)
from pchome_agent.profiles import Profile, Window
from pchome_agent.runtime import Runtime
from pchome_agent.store.db import Store
from test_models_activity import hosts
from test_runtime import ENV, FakeClient, FakeEnforcer, FakeNintendo

TZ = ZoneInfo("Europe/Paris")
SAT = datetime(2026, 11, 28, 17, 45, tzinfo=TZ)              # a Saturday: isoweekday 6
KID, DEV, DEV2 = "child-0001", "dev-aaaa", "dev-bbbb"
SAPISID, KEY, GKEY = "sapisid-secret-value", "service-key-secret", "google-web-key-test"
FLENV = {**ENV, "FAMILYLINK_GOOGLE_API_KEY": GKEY}
PHONE_MAC = "02:00:00:00:00:0d"


def ms(dt: datetime, minutes: float = 0) -> str:
    return str(int((dt.timestamp() + minutes * 60) * 1000))


def block(dev=DEV, override=None, used_ms=0, rows=(), typed=(), size=34):
    b = [None] * size
    b[0] = override
    for i, r in rows:
        b[i] = r
    b[20] = used_ms
    b[25] = dev
    if typed:
        b[30] = list(typed)
    return b


def bonus(created: str, seconds, dev=DEV):
    return ["0000-uuid", created, 10, dev, "", None, None, None, "parent", None, None, None, None, [[seconds]]]


def bed(day=6, state=2, start=(19, 0), end=(10, 0), key="CAMQbed"):
    return [key, day, state, list(start), list(end), "1", "2", "policy-x"]


DAILY0 = (2, ["CAEQBg", 6, 2, 0, "1", "2"])                  # today's limit: 0 min, on


# -- parsing ---------------------------------------------------------------------------
def test_bonus_replaces_the_daily_limit():
    b = block(override=bonus(ms(SAT, -25), 2700), used_ms=4944842, rows=[DAILY0, (27, bed())],
              typed=[[bed(), 1, 1], [bed(state=1, start=(8, 0), end=(15, 0), key="CAMQsch"), 0, 2]])
    st = parse_applied([None, [b]], SAT)[DEV]
    assert (st["locked"], st["reason"], st["remaining_min"], st["used_min"]) == (False, "temps bonus", 20, 82)
    assert st["daily_limit_min"] == 0 and st["bedtime"] == "19:00-10:00" and not st["bedtime_active"]
    assert not st["school_active"] and st["school"] is None           # school time off today
    assert abs(st["bonus_until"] - (SAT.timestamp() + 20 * 60)) < 1


def test_bonus_over_then_limit_reached_then_bedtime():
    b = block(override=bonus(ms(SAT, -60), 1800), used_ms=3_600_000, rows=[DAILY0, (27, bed())])
    st = parse_applied([None, [b]], SAT)[DEV]
    assert (st["locked"], st["reason"], st["remaining_min"], st["bonus_until"]) == \
        (True, "temps d'écran épuisé", 0, None)
    st = parse_applied([None, [b]], SAT.replace(hour=20))[DEV]
    assert (st["locked"], st["reason"], st["bedtime_active"]) == (True, "heure du coucher", True)


def test_yesterday_bedtime_still_running_in_the_morning():
    sunday_7h = datetime(2026, 11, 29, 7, 0, tzinfo=TZ)
    b = block(rows=[(27, bed(day=6))])
    st = parse_applied([None, [b]], sunday_7h)[DEV]
    assert st["bedtime_active"] and st["locked"] and st["remaining_min"] is None
    assert not parse_applied([None, [b]], sunday_7h.replace(hour=11))[DEV]["bedtime_active"]


def test_parent_lock_and_unlock_win():
    lock = [None, None, 1, DEV]
    st = parse_applied([None, [block(override=lock)]], SAT)[DEV]
    assert (st["locked"], st["reason"]) == (True, "verrouillé par un parent")
    unlock = [None, None, 4, DEV]
    st = parse_applied([None, [block(override=unlock, rows=[(27, bed())])]], SAT.replace(hour=21))[DEV]
    assert (st["locked"], st["reason"], st["bedtime_active"]) == (False, "déverrouillé par un parent", True)


def test_daily_limit_rules_and_string_numbers():
    rows = [(2, ["CAEQBg", 6, 2, 120, "1", "2"]), (3, ["CAEQBw", 7, 2, 30, "1", "2"])]
    st = parse_applied([None, [block(used_ms="1800000", rows=rows)]], SAT)[DEV]
    assert (st["daily_limit_min"], st["used_min"], st["remaining_min"], st["locked"]) == (120, 30, 90, False)
    late = [(12, ["CAEQBg", 6, 2, 120, "1", "2"])]               # index >= 10: not the effective row
    st = parse_applied([None, [block(rows=late)]], SAT)[DEV]
    assert st["daily_limit_min"] is None and st["remaining_min"] is None and not st["locked"]
    st = parse_applied([None, [block(override=bonus(ms(SAT, -1), "1800"), rows=[DAILY0])]], SAT)[DEV]
    assert st["remaining_min"] == 29 and not st["locked"]


def test_school_time_from_the_typed_section():
    sch = bed(start=(8, 0), end=(15, 0), key="11111111-2222-3333-4444-555555555555")
    b = block(rows=[(27, sch)], typed=[[sch, 4, 2]])
    st = parse_applied([None, [b]], SAT.replace(hour=10))[DEV]
    assert (st["school_active"], st["locked"], st["reason"]) == (True, True, "temps scolaire")


def test_device_id_and_bad_answers():
    st = parse_applied([None, [block(dev=DEV2), [1, 2], "x"]], SAT)
    assert list(st) == [DEV2]
    for bad in ({}, [None], [None, "x"], None):
        with pytest.raises(FamilyLinkError):
            parse_applied(bad, SAT)


MEMBERS = {"myUserId": "parent-2", "members": [
    {"userId": "parent-1", "role": "headOfHousehold", "profile": {"displayName": "P1", "email": "p1@example.com"}},
    {"userId": "parent-2", "role": "parent", "profile": {"displayName": "P2", "email": "p2@example.com"}},
    {"userId": KID, "role": "member", "profile": {"displayName": "Kid A B", "givenName": "Kid A"},
     "memberSupervisionInfo": {"isSupervisedMember": True}}]}
APPS = {"apps": [], "deviceInfo": [
    {"deviceId": DEV, "displayInfo": {"friendlyName": "Phone A", "model": "M1", "lastActivityTimeMillis": "1700000000000"},
     "capabilityInfo": {"capabilities": ["capabilityBedtime"]}},
    {"deviceId": DEV2, "displayInfo": {"defaultFriendlyName": "Tablet"}}]}


def test_members_and_devices():
    m = parse_members(MEMBERS)
    assert m["account"] == {"id": "parent-2", "email": "p2@example.com", "role": "parent"}
    assert m["children"] == [{"id": KID, "name": "Kid A"}]
    d = parse_devices(APPS)
    assert [x["name"] for x in d] == ["Phone A", "Tablet"] and d[0]["time_limits"] and not d[1]["time_limits"]
    assert d[0]["last_activity_ts"] == 1_700_000_000 and d[1]["model"] is None
    with pytest.raises(FamilyLinkError):
        parse_members([1, 2])


# -- client ------------------------------------------------------------------------------
COOKIES = [{"name": "SAPISID", "value": "regional", "domain": ".google.fr"},
           {"name": "SAPISID", "value": SAPISID, "domain": ".google.com"},
           {"name": "SID", "value": "sid-secret", "domain": ".google.com"}]


class FakeHttp:
    """The login service and Google, simulated. Records every call (url, headers)."""

    def __init__(self):
        self.calls, self.service_status, self.google_status = [], 200, 200
        self.methods, self.auth = [], "started"
        self.cookies = list(COOKIES)
        self.applied = [None, [block(override=bonus(ms(SAT, -25), 2700), used_ms=4944842, rows=[DAILY0])]]

    def google_calls(self):
        return [c for c in self.calls if c[0].startswith(fl.GOOGLE_BASE)]

    def __call__(self, url, headers, timeout, method="GET"):
        self.calls.append((url, dict(headers)))
        self.methods.append((method, url))
        if url == "http://svc:8099/api/cookies/check":
            return 200, json.dumps({"exists": bool(self.cookies)}).encode()
        if url.startswith("http://svc:8099"):
            if headers.get("X-API-Key") != KEY:
                return 403, b'{"detail":"Invalid or missing API key"}'
            if url.endswith("/api/auth/start") and method == "POST":
                return 200, b'{"session_id": "sess-1", "status": "started"}'
            if "/api/auth/status/" in url:
                return 200, json.dumps({"status": self.auth, "has_cookies": self.auth == "completed",
                                        "error": None, "cookie_count": 3}).encode()
            return self.service_status, json.dumps({"status": "success", "cookies": self.cookies}).encode()
        assert method == "GET", url                      # never anything else than GET to Google
        if self.google_status != 200:
            return self.google_status, b"{}"
        if url.endswith("/families/mine/members"):
            return 200, json.dumps(MEMBERS).encode()
        if "/appsandusage" in url:
            return 200, json.dumps(APPS).encode()
        if "/appliedTimeLimits" in url:
            return 200, json.dumps(self.applied).encode()
        return 404, b"{}"


def test_cookies_and_signature():
    assert pick_cookies(COOKIES)["SAPISID"] == SAPISID
    http = FakeHttp()
    c = FamilyLinkClient("http://svc:8099/", KEY, GKEY, http, clock=lambda: 1_700_000_000.4)
    jar = c.cookie_jar()
    c.members(jar)
    url, h = http.calls[-1]
    ts = 1_700_000_000
    assert url == fl.GOOGLE_BASE + "/families/mine/members"
    want = hashlib.sha1(f"{ts} {SAPISID} https://familylink.google.com".encode()).hexdigest()
    assert h["Authorization"] == f"SAPISIDHASH {ts}_{want}" == "SAPISIDHASH " + sapisidhash(SAPISID, ts)
    assert h["Origin"] == "https://familylink.google.com" and "SAPISID=" + SAPISID in h["Cookie"]
    assert h["X-Goog-Api-Key"] == GKEY
    c.applied_time_limits(jar, KID)
    url, h = http.calls[-1]
    assert url.endswith(f"/people/{KID}/appliedTimeLimits?capabilities=TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME")
    assert h["Content-Type"] == "application/json+protobuf"


def test_transport_get_by_default_and_no_redirect():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    hits = []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    target = ThreadingHTTPServer(("127.0.0.1", 0), Target)

    class Redirect(BaseHTTPRequestHandler):
        def _go(self):
            hits.append(("first", self.command))
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_address[1]}/stolen")
            self.end_headers()
        do_GET = do_POST = _go

        def log_message(self, *a):
            pass

    first = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    for srv in (target, first):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{first.server_address[1]}/api/cookies"
        assert fl.http_get(url, {"X-API-Key": KEY, "Cookie": "SAPISID=x"}, 5)[0] == 302
        assert fl.http_get(url, {"X-API-Key": KEY}, 5, method="POST")[0] == 302
        assert hits == [("first", "GET"), ("first", "POST")]          # the redirect is never followed
        with pytest.raises(ValueError):
            fl.http_get(url, {}, 5, method="DELETE")
    finally:
        target.shutdown()
        first.shutdown()
    # a 3xx: service = error, Google = session over (sent to its sign-in page)
    c = FamilyLinkClient("http://svc", KEY, GKEY, lambda url, h, t, method="GET": (302, b""))
    with pytest.raises(FamilyLinkError, match="redirection"):
        c.cookie_jar()
    with pytest.raises(fl.SessionExpired):
        c.members({"SAPISID": "x"})


def manager(http, clock):
    m = FamilyLinkManager("Europe/Paris", fetch=http, clock=lambda: clock["t"], start_thread=False)
    events = []
    m.on_event = lambda level, msg: events.append((level, msg))
    m.apply("http://svc:8099", KEY, GKEY)
    return m, events


def test_manager_reads_children_devices_and_state():
    http, clock = FakeHttp(), {"t": SAT.timestamp()}
    m, events = manager(http, clock)
    assert m.status()["state"] == "never"
    assert m.device(KID, DEV)["error"] == "lecture Family Link…"
    m.read()
    st = m.status()
    assert st["state"] == "ok" and st["account"]["role"] == "parent"
    assert [(c["id"], [d["id"] for d in c["devices"]]) for c in st["children"]] == [(KID, [DEV, DEV2])]
    v = m.device(KID, DEV)
    assert v["healthy"] and v["read"] == "allowed" and v["remaining_min"] == 20 and v["used_min"] == 82
    assert v["child_name"] == "Kid A" and v["device_name"] == "Phone A" and not v["read_only"]   # written since 0.23
    assert m.device(KID, DEV2)["error"] == "appareil Family Link introuvable"   # no state read for it
    assert m.device("other", DEV)["error"] == "appareil Family Link introuvable"
    n = len(http.google_calls())
    m.read()                                     # devices are not read again within the hour
    assert len(http.google_calls()) == n + 1
    clock["t"] += fl.FRESH_S + 1
    assert m.device(KID, DEV)["error"] == "état Family Link périmé"
    assert [lvl for lvl, _ in events] == ["ok"]


def test_expired_session_is_not_retried_in_a_loop():
    http, clock = FakeHttp(), {"t": SAT.timestamp()}
    m, events = manager(http, clock)
    m.read()
    http.google_status = 401
    m.read()
    assert m.status()["state"] == "expired" and "expirée" in m.device(KID, DEV)["error"]
    n = len(http.google_calls())
    for _ in range(5):                           # same session: only the local service is asked
        clock["t"] += fl.POLL_S
        m.read()
    assert len(http.google_calls()) == n
    assert sum(1 for lvl, _ in events if lvl == "error") == 1
    http.google_status = 200                     # new sign-in in the login service
    http.cookies = [{"name": "SAPISID", "value": "new-session", "domain": ".google.com"}]
    m.read()
    assert m.status()["state"] == "ok" and len(http.google_calls()) > n
    assert events[-1][0] == "ok" and "rétablie" in events[-1][1]


def test_service_errors():
    http, clock = FakeHttp(), {"t": SAT.timestamp()}
    m, _ = manager(http, clock)
    m.apply("http://svc:8099", "wrong-key", GKEY)
    m.read()
    assert m.status()["state"] == "error" and "clé d'API refusée" in m.status()["error"]
    http.service_status = 404
    m.apply("http://svc:8099", KEY, GKEY)
    m.read()
    assert m.status()["state"] == "expired"
    http.service_status, http.cookies = 200, [{"name": "SID", "value": "x", "domain": ".google.com"}]
    m.read()
    assert m.status()["state"] == "expired"      # no SAPISID: no Google session
    assert http.google_calls() == []


def test_on_demand_reading_is_bounded():
    http, clock = FakeHttp(), {"t": SAT.timestamp()}
    m, _ = manager(http, clock)
    m.read()
    m._wake.clear()
    m.wanted()
    assert not m._wake.is_set()
    clock["t"] += fl.ON_DEMAND_S
    m.wanted()
    assert m._wake.is_set()
    n = len(http.calls)
    m.refresh()                                  # « Actualiser »: full reading
    assert len(http.calls) > n
    n = len(http.calls)
    assert m.refresh()["skipped"] is True        # again at once: refused (bounded), said so
    assert len(http.calls) == n


def test_no_secret_in_the_manager_views():
    http, clock = FakeHttp(), {"t": SAT.timestamp()}
    m, events = manager(http, clock)
    m.read()
    text = json.dumps([m.status(), m.device(KID, DEV), events])
    assert SAPISID not in text and "sid-secret" not in text and KEY not in text


def test_403_is_retried_later_not_a_dead_session():
    http, clock = FakeHttp(), {"t": SAT.timestamp()}
    m, events = manager(http, clock)
    m.read()
    http.google_status = 403
    delays = []
    for _ in range(4):
        n = len(http.google_calls())
        m.read()
        assert len(http.google_calls()) > n and m.status()["state"] == "error"
        delays.append(m._retry_at - clock["t"])
        n = len(http.google_calls())
        clock["t"] += 60
        m.read()                                 # within the delay: nothing sent
        assert len(http.google_calls()) == n
        clock["t"] = m._retry_at
    assert delays == [300, 900, 3600, 3600] and "HTTP 403" in m.status()["error"]
    http.google_status = 200
    m.read()
    assert m.status()["state"] == "ok" and m._refused == 0


def test_without_google_key_reading_is_disabled():
    http, clock = FakeHttp(), {"t": SAT.timestamp()}
    m = FamilyLinkManager("Europe/Paris", fetch=http, clock=lambda: clock["t"], start_thread=False)
    m.apply("http://svc:8099", KEY, None)
    m.read()
    assert not m.configured and http.calls == [] and "FAMILYLINK_GOOGLE_API_KEY" in m.status()["error"]
    assert "FAMILYLINK_GOOGLE_API_KEY" in m.device(KID, DEV)["error"]


def test_sign_in_started_by_the_server():
    http, clock = FakeHttp(), {"t": SAT.timestamp()}
    m, events = manager(http, clock)
    res = m.start_auth()
    assert res == {"novnc_url": "http://svc:6080/vnc.html?autoconnect=true"} and KEY not in json.dumps(res)
    assert ("POST", "http://svc:8099/api/auth/start") in http.methods
    assert m.status()["login_running"]
    st = m.auth_status()
    assert st["login"]["status"] == "started" and st["cookies_exist"] is True and KEY not in json.dumps(st)
    http.auth = "completed"
    m._wake.clear()
    assert m.auth_status()["login"]["status"] == "completed" and m._wake.is_set()
    assert not m.status()["login_running"] and m.auth_status()["login"] is None
    assert all(meth == "GET" for meth, u in http.methods if not u.endswith("/api/auth/start"))


def test_reading_of_an_older_setup_is_dropped():
    http, clock = FakeHttp(), {"t": SAT.timestamp()}
    m, _ = manager(http, clock)
    real = http.__call__

    def switch_during(url, headers, timeout, method="GET"):
        if "/appliedTimeLimits" in url:
            m.apply("http://svc:8099", KEY + "2", GKEY)      # settings changed while reading
        return real(url, headers, timeout, method)
    m._fetch = switch_during
    m._client._fetch = switch_during
    m.read()
    assert m.status()["state"] == "never" and m.status()["children"] == []


def test_bonus_counts_down_between_readings_and_morning_bedtime():
    http, clock = FakeHttp(), {"t": SAT.timestamp()}
    m, _ = manager(http, clock)
    m.read()
    clock["t"] += 10 * 60
    assert m.device(KID, DEV)["remaining_min"] == 10
    clock["t"] += 11 * 60
    v = m.device(KID, DEV)
    assert v["locked"] is None and v["read"] is None and "terminé" in v["reason"]
    # yesterday's row decides the morning: Friday 21:00-07:00, Saturday 19:00-10:00, Saturday 08:00
    rows = [(27, bed(day=6)), (28, bed(day=5, start=(21, 0), end=(7, 0), key="CAMQfri"))]
    st = parse_applied([None, [block(rows=rows)]], SAT.replace(hour=8))[DEV]
    assert not st["bedtime_active"] and st["bedtime"] == "19:00-10:00"
    st = parse_applied([None, [block(rows=rows)]], SAT.replace(hour=6))[DEV]
    assert st["bedtime_active"]


def test_caeq_prefix_is_bedtime_without_typed_section():
    row = ["CAEQAg", 6, 2, [8, 0], [12, 0], "1", "2", "account-specific"]
    st = parse_applied([None, [block(rows=[(27, row)])]], SAT.replace(hour=9))[DEV]
    assert st["bedtime_active"] and st["reason"] == "heure du coucher"


# -- settings and equipment ----------------------------------------------------------------
@pytest.fixture
def env(monkeypatch):
    clock = {"t": SAT.timestamp()}
    monkeypatch.setattr(rt.time, "time", lambda: clock["t"])
    store = Store(":memory:")
    store.record_hosts(1.0, hosts())
    http = FakeHttp()
    man = FamilyLinkManager("Europe/Paris", fetch=http, clock=lambda: clock["t"], start_thread=False)
    r = Runtime(Config.from_env(FLENV), store, FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo(), None, man)
    r.apply_all()
    return r, store, http, clock


def test_settings_secret_never_sent_back(env):
    r, store, http, _ = env
    pub = r.public()["familylink"]
    assert pub["available"] and not pub["api_key_set"] and pub["status"]["state"] == "unconfigured"
    r.update_familylink("http://svc:8099/", KEY, "parent@example.com")
    pub = r.public()
    assert pub["familylink"]["url"] == "http://svc:8099" and pub["familylink"]["api_key_set"]
    assert pub["familylink"]["email"] == "parent@example.com" and pub["familylink"]["url_source"] == "page"
    r.familylink.read()
    text = json.dumps(r.public()) + json.dumps(store.events())
    assert KEY not in text and SAPISID not in text
    res = r.familylink_login_start()                 # the key stays on the server
    assert res == {"novnc_url": "http://svc:6080/vnc.html?autoconnect=true"}
    assert pub["familylink"]["google_key_set"] and GKEY not in json.dumps(r.public())
    r.update_familylink("http://svc:8099", "", "parent@example.com")                  # empty key = keep
    assert r.get("familylink_api_key") == KEY
    with pytest.raises(ValueError):                  # the old key is never sent to a new address
        r.update_familylink("http://other:8099", "", "")
    for bad in (("ftp://x", None, None), ("http://", None, None), ("http://svc?x=1", None, None),
                ("http://user:pw@svc", None, None), ("http://svc/path", None, None),
                ("http://svc", "a b", None), ("http://svc", None, "not-an-email"), (3, None, None)):
        with pytest.raises(ValueError):
            r.update_familylink(*bad)
    r.familylink_forget()
    assert not r.public()["familylink"]["api_key_set"] and not r.familylink.configured
    with pytest.raises(ValueError):
        r.familylink_login_start()
    with pytest.raises(ValueError):
        r.familylink_refresh()


def test_environment_is_the_starting_value(monkeypatch):
    man = FamilyLinkManager("Europe/Paris", fetch=FakeHttp(), start_thread=False)
    cfg = Config.from_env({**FLENV, "FAMILYLINK_URL": "http://svc:8099/", "FAMILYLINK_API_KEY": KEY})
    r = Runtime(cfg, Store(":memory:"), FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo(), None, man)
    r.apply_all()
    pub = r.public()["familylink"]
    assert pub["url"] == "http://svc:8099" and pub["url_source"] == "env" and pub["api_key_set"]
    assert man.configured and KEY not in json.dumps(pub)


def test_familylink_equipment(env):
    r, store, http, clock = env
    pid = store.save_profile(Profile(0, "Soir", False, tuple(Window(d, 18 * 60, 20 * 60) for d in range(7))))
    base = {"name": "Phone", "platform": "familylink", "profile_id": pid, "macs": [PHONE_MAC]}
    with pytest.raises(ValueError):
        r.save_equipment(0, base)                                    # child and device required
    r.update_familylink("http://svc:8099", KEY, "")
    r.familylink.read()
    with pytest.raises(ValueError):
        r.save_equipment(0, {**base, "fl_child_id": KID, "fl_device_id": "dev-unknown"})
    with pytest.raises(ValueError):
        r.save_equipment(0, {**base, "fl_child_id": KID, "fl_device_id": "bad id!"})
    st = r.save_equipment(0, {**base, "fl_child_id": KID, "fl_device_id": DEV})
    eq = store.equipment(st["id"])
    assert (eq["fl_child_id"], eq["fl_device_id"], eq["platform"]) == (KID, DEV, "familylink")
    assert st["familylink"] == {"child_id": KID, "device_id": DEV}
    pv = st["platform_view"]
    assert pv["read"] == "allowed" and pv["remaining_min"] == 20 and not pv["read_only"]
    assert pv["bonus_external"] and pv["wanted"] == {"state": "locked", "until": None}   # bonus of another parent
    with pytest.raises(ValueError):                                  # one equipment per Family Link device
        r.save_equipment(0, {**base, "name": "Other", "macs": [], "fl_child_id": KID, "fl_device_id": DEV})
    # the Wi-Fi follows the planning and the extra time as for any equipment; nothing written to Google
    # here: the phone runs a bonus posted by another parent (left alone, 0.23)
    assert r.equipment_rule(PHONE_MAC)[0] is True                    # 17:45, closed: Family Link first (0.23.6)
    clock["t"] += r._fl_block_s
    assert r.equipment_rule(PHONE_MAC)[0] is True                    # the Wi-Fi is never cut while it is reliable
    r._fl_mode = "planning"                                          # FL_WIFI=planning: the 0.23.2 sequence
    assert r.equipment_rule(PHONE_MAC)[0] is False                   # cut (planning 18:00-20:00)
    r._fl_mode = "familylink"
    r.familylink.read()
    r.equipment_add(st["id"], 30)
    assert r.equipment_rule(PHONE_MAC)[0] is True
    r.enforcer.mode = "on"
    r.sync_platforms()
    r.delete_equipment(st["id"])
    assert all(u.startswith("http://svc:8099/api/cookies") or "/families/" in u or "/people/" in u
               for u, _ in http.calls)
    # page open: Family Link read again, bounded
    st = r.save_equipment(0, {**base, "fl_child_id": KID, "fl_device_id": DEV})
    r.familylink._wake.clear()
    r.familylink_wanted()
    assert not r.familylink._wake.is_set()
    clock["t"] += fl.ON_DEMAND_S
    r.familylink_wanted()
    assert r.familylink._wake.is_set()
    # back to platform « none »: the Family Link choice is dropped
    st = r.save_equipment(st["id"], {**base, "platform": "none"})
    assert store.equipment(st["id"])["fl_device_id"] is None and "familylink" not in st


def test_equipment_without_familylink_module():
    store = Store(":memory:")
    store.record_hosts(1.0, hosts())
    r = Runtime(Config.from_env(ENV), store, FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo())
    r.apply_all()
    assert not r.public()["familylink"]["available"]
    st = r.save_equipment(0, {"name": "Phone", "platform": "familylink", "profile_id": None,
                              "macs": [PHONE_MAC], "fl_child_id": KID, "fl_device_id": DEV})
    assert st["platform_view"]["error"] == "module Family Link absent de cette image"


def test_schema_migration_adds_the_familylink_columns(tmp_path):
    db = tmp_path / "old.sqlite"
    con = sqlite3.connect(db)
    con.executescript("""CREATE TABLE equipment (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
        platform TEXT NOT NULL DEFAULT 'none', profile_id INTEGER, timer_until REAL, platform_state TEXT,
        platform_ts REAL);
        INSERT INTO equipment(name, platform) VALUES ('TV', 'none');""")
    con.commit()
    con.close()
    store = Store(str(db))
    eq = store.equipments()[0]
    assert eq["name"] == "TV" and eq["fl_child_id"] is None and eq["fl_device_id"] is None
    eid = store.save_equipment(0, "Phone", "familylink", None, [], (KID, DEV))
    assert store.equipment(eid)["fl_device_id"] == DEV
    Store(str(db))                                                   # opening again: nothing to add


def test_api_routes(env):
    import urllib.request
    from pchome_agent.api import make_handler, serve
    import threading
    r, store, http, _ = env

    class Col:
        last_ok_ts, last_error, started_ts = None, None, None
        client = type("C", (), {"last_latency_s": None})()

    h = serve("127.0.0.1", 0, make_handler(store, Col(), "tok", 10, r.ctx, runtime=r))
    threading.Thread(target=h.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{h.server_address[1]}"
    auth = {"Authorization": "Bearer tok"}

    def call(method, path, body=None):
        req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None
                                     else None, headers={"Content-Type": "application/json", **auth})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    try:
        code, body = call("PUT", "/api/settings/familylink", {"url": "http://svc:8099", "api_key": KEY, "email": ""})
        assert code == 200 and body["settings"]["familylink"]["api_key_set"] and KEY not in json.dumps(body)
        code, body = call("GET", "/api/settings")
        assert code == 200 and KEY not in json.dumps(body)
        code, body = call("POST", "/api/settings/familylink/refresh", {})
        assert code == 200 and body["result"]["state"] == "ok" and SAPISID not in json.dumps(body)
        code, body = call("POST", "/api/settings/familylink/login", {})
        assert code == 200 and body["result"]["novnc_url"].endswith(":6080/vnc.html?autoconnect=true")
        assert KEY not in json.dumps(body)
        code, body = call("GET", "/api/settings/familylink/auth")
        assert code == 200 and body["login"]["status"] == "started" and KEY not in json.dumps(body)
        code, body = call("PUT", "/api/settings/familylink", {"url": "ftp://x"})
        assert code == 400
        code, body = call("GET", "/api/equipment")
        assert code == 200
        code, body = call("DELETE", "/api/settings/familylink")
        assert code == 200 and not body["settings"]["familylink"]["api_key_set"]
    finally:
        h.shutdown()
    # with a token (or a login), a visitor that is not signed in never gets the key
    auth.clear()
    r.update_familylink("http://svc:8099", KEY, "")
    h = serve("127.0.0.1", 0, make_handler(store, Col(), "tok", 10, r.ctx, runtime=r))
    threading.Thread(target=h.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{h.server_address[1]}"
    try:
        for method, path in (("POST", "/api/settings/familylink/login"), ("GET", "/api/settings")):
            code, body = call(method, path, {} if method == "POST" else None)
            assert code == 401 and KEY not in json.dumps(body)
    finally:
        h.shutdown()


# -- second review (N1-N6) ---------------------------------------------------------------
def test_bonus_over_in_error_does_not_read_every_30_s():
    http, clock = FakeHttp(), {"t": SAT.timestamp()}
    m, _ = manager(http, clock)
    m.read()
    clock["t"] += 21 * 60                       # bonus over since the reading
    http.google_status = 500
    reads = 0
    for _ in range(60):                         # page open 10 min: equipment read every 10 s
        clock["t"] += 10
        m.device(KID, DEV)
        m.wanted()
        if m._wake.is_set():
            m._wake.clear()
            n = len(http.google_calls())
            m.read()
            reads += len(http.google_calls()) > n
    assert m.status()["state"] == "error" and reads <= 6     # page pace (2 min), not every 30 s


def test_missing_google_key_message_and_empty_address(env):
    r, store, http, _ = env
    r.cfg = Config.from_env(ENV)                  # no FAMILYLINK_GOOGLE_API_KEY
    r.update_familylink("http://svc:8099", KEY, "")
    for fn in (r.familylink_login_start, r.familylink_refresh):
        with pytest.raises(ValueError, match="FAMILYLINK_GOOGLE_API_KEY"):
            fn()
    r.update_familylink("", "", "")              # clearing the address keeps the key, nothing is sent
    assert r.get("familylink_url") == "" and r.get("familylink_api_key") == KEY
    with pytest.raises(ValueError, match="adresse du service et clé"):
        r.familylink_login_start()


def test_sign_in_followed_10_min_at_most_and_novnc_address():
    http, clock = FakeHttp(), {"t": SAT.timestamp()}
    m, _ = manager(http, clock)
    m.start_auth()
    assert m.status()["login_running"]
    clock["t"] += fl.AUTH_MAX_S + 1
    assert m.auth_status()["login"]["status"] == "timeout" and not m.status()["login_running"]
    m.start_auth()
    clock["t"] += fl.AUTH_MAX_S + 1
    assert not m.status()["login_running"]
    assert FamilyLinkClient("https://[fd00::5]:8099", KEY, GKEY).novnc_url() == \
        "http://[fd00::5]:6080/vnc.html?autoconnect=true"


def test_sign_in_refused_when_the_page_is_open(env):
    import threading
    import urllib.request
    from pchome_agent.api import make_handler, serve
    r, store, http, _ = env
    r.update_familylink("http://svc:8099", KEY, "")

    class Col:
        last_ok_ts, last_error, started_ts = None, None, None
        client = type("C", (), {"last_latency_s": None})()

    h = serve("127.0.0.1", 0, make_handler(store, Col(), None, 10, r.ctx, runtime=r))   # no token, no login
    threading.Thread(target=h.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{h.server_address[1]}/api/settings/familylink/login",
                                     method="POST", data=b"{}", headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        assert e.value.code == 403 and "sans mot de passe" in json.loads(e.value.read())["error"]
        assert not any(u.endswith("/api/auth/start") for _, u in http.methods)
    finally:
        h.shutdown()
