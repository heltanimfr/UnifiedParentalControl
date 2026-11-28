"""Family Link writes (0.23, phase 3): lock, unlock, bonus and its cancellation, driven by the
equipment rule. Google is simulated (FakeGoogle keeps the overrides of each device and answers
appliedTimeLimits from them): nothing is ever sent to Google. All names and ids are made up."""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from pchome_agent import familylink as fl
from pchome_agent import runtime as rt
from pchome_agent.api import Ctx
from pchome_agent.config import Config
from pchome_agent.familylink import FamilyLinkClient, FamilyLinkManager, google_write_allowed
from pchome_agent.profiles import Profile, Window
from pchome_agent.runtime import Runtime
from pchome_agent.store.db import Store
from test_familylink import DAILY0, DEV, DEV2, FLENV, KEY, GKEY, KID, PHONE_MAC, TZ, FakeHttp, bed, block, ms
from test_models_activity import hosts
from test_runtime import FakeClient, FakeEnforcer, FakeNintendo

T0 = datetime(2026, 11, 28, 15, 0, tzinfo=TZ)        # Saturday 15:00, planning « Soir » 18:00-20:00 closed
BASE = fl.GOOGLE_BASE
ME, OTHER = "parent-2", "parent-1"                    # signed-in (dedicated) parent, the other parent


class FakeGoogle(FakeHttp):
    """FakeHttp plus the two write endpoints. Each device holds at most one override at [0]
    (the most recent, as appliedTimeLimits shows it)."""

    def __init__(self, clock):
        super().__init__()
        self.clock, self.ov, self.rows = clock, {}, {}
        self.posts: list[tuple[str, object, str | None, bytes]] = []
        self.post_status, self.inert, self.echo_id, self.on_post, self.n = 200, False, True, None, 0

    def gets(self):
        return [u for m, u in self.methods if m == "GET" and u.startswith(BASE)]

    def __call__(self, url, headers, timeout, method="GET", data=None):
        if method == "POST" and url.startswith(BASE):
            assert google_write_allowed(url), url                      # never another Google POST
            self.calls.append((url, dict(headers)))
            self.methods.append((method, url))
            body = json.loads(data) if data else None
            self.posts.append((url, body, headers.get("Content-Type"), data))
            if self.on_post:
                hook, self.on_post = self.on_post, None
                hook(url, body)
            if self.post_status != 200:
                return self.post_status, b"{}"
            now_ms = str(int(self.clock["t"] * 1000))
            if url.endswith(":batchCreate"):
                item = body[2][0]
                self.n += 1
                oid = f"{self.n:08x}-0000-4000-8000-00000000000{self.n % 10}"
                rec = [oid, now_ms, item[2], item[3], None, None, None, None, ME]
                if item[2] == 10:
                    rec += [None] * 4 + [[[item[13][0][0]]]]
                if not self.inert:
                    self.ov[item[3]] = rec
                return 200, json.dumps([[rec]] if self.echo_id else [[]]).encode()
            oid = url.split("/timeLimitOverride/")[1].split("?")[0]
            for dev, rec in list(self.ov.items()):
                if rec and rec[0] == oid:
                    del self.ov[dev]
                    return 200, b"[]"
            return 404, b"{}"
        if "/appliedTimeLimits" in url:
            self.applied = [None, [block(dev=d, override=self.ov.get(d), rows=self.rows.get(d, ()))
                                   for d in (DEV, DEV2)]]
        return super().__call__(url, headers, timeout, method)


def DEL(oid):
    return f"/people/{KID}/timeLimitOverride/{oid}?$httpMethod=DELETE"


def lock_body(action):
    return [None, KID, [[None, None, action, DEV]], [1]]


def bonus_body(seconds):
    return [None, KID, [[None, None, 10, DEV, None, None, None, None, None, None, None, None, None,
                         [[str(seconds), 0]]]], [1]]


def ext_bonus(by, clock, minutes_ago=5, seconds=1800, oid="ext-bonus-0001"):
    t = datetime.fromtimestamp(clock["t"], TZ)
    return [oid, ms(t, -minutes_ago), 10, DEV, "", None, None, None, by, None, None, None, None, [[str(seconds)]]]


@pytest.fixture
def w(monkeypatch):
    clock = {"t": T0.timestamp()}
    monkeypatch.setattr(rt.time, "time", lambda: clock["t"])
    store = Store(":memory:")
    store.record_hosts(1.0, hosts())
    http = FakeGoogle(clock)
    man = FamilyLinkManager("Europe/Paris", fetch=http, clock=lambda: clock["t"], start_thread=False)
    r = Runtime(Config.from_env(FLENV), store, FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo(), None, man)
    r.apply_all()
    r.enforcer.mode = "on"
    r._fl_verify_s = (0, 0)
    r.update_familylink("http://svc:8099", KEY, "")
    man.read()
    pid = store.save_profile(Profile(0, "Soir", False, tuple(Window(d, 18 * 60, 20 * 60) for d in range(7))))
    eid = r.save_equipment(0, {"name": "Phone", "platform": "familylink", "profile_id": pid, "macs": [PHONE_MAC],
                               "fl_child_id": KID, "fl_device_id": DEV})["id"]

    class W:
        pass
    x = W()
    x.r, x.store, x.http, x.clock, x.eid, x.man = r, store, http, clock, eid, man

    def tick(minutes):                     # time passes, Family Link read again (as the thread does)
        clock["t"] += minutes * 60
        man.read()
    x.tick = tick
    x.bodies = lambda: [(u.replace(BASE, ""), b) for u, b, _, _ in http.posts]
    x.eq = lambda: store.equipment(eid)
    x.pv = lambda: next(e for e in r.equipment_status() if e["id"] == eid)["platform_view"]
    x.events = lambda: [e["message"] for e in store.events()]
    return x


# -- allow list and transport ----------------------------------------------------------------
def test_write_allow_list_is_explicit():
    ok = [f"{BASE}/people/{KID}/timeLimitOverrides:batchCreate",
          f"{BASE}/people/{KID}/timeLimitOverride/0000aaaa-0000-4000-8000-000000000001?$httpMethod=DELETE"]
    bad = [f"{BASE}/people/{KID}/timeLimit:update?$httpMethod=PUT",
           f"{BASE}/people/{KID}/apps:updateRestrictions",
           f"{BASE}/people/settingResources:performAction",
           f"{BASE}/people/{KID}/timeLimitOverrides:batchCreate?x=1",
           f"{BASE}/people/{KID}/timeLimitOverride/abc",                              # DELETE without its query
           f"{BASE}/people/{KID}/timeLimitOverride/abc?$httpMethod=DELETE&x=1",
           f"{BASE}/people/{KID}/timeLimitOverride/abc?$httpMethod=PUT",
           f"{BASE}/people/{KID}/timeLimitOverrides:batchCreate#f",
           f"{BASE}/people/../families/timeLimitOverrides:batchCreate",
           f"{BASE}/people/a/b/timeLimitOverrides:batchCreate",
           BASE.replace("https://", "http://") + f"/people/{KID}/timeLimitOverrides:batchCreate",
           BASE.replace("clients6.google.com", "clients6.google.com.evil.example") + f"/people/{KID}/timeLimitOverrides:batchCreate",
           BASE.replace(".com/", ".com:8443/") + f"/people/{KID}/timeLimitOverrides:batchCreate",
           f"{BASE}/families/mine/members"]
    assert all(google_write_allowed(u) for u in ok)
    assert not any(google_write_allowed(u) for u in bad)
    for u in bad:                                         # refused by the transport before anything is sent
        if fl.is_google(u):
            with pytest.raises(ValueError):
                fl.http_get(u, {}, 1, method="POST", data=b"[]")
    with pytest.raises(ValueError):
        fl.http_get("http://svc:8099/api/auth/start", {}, 1, method="POST", data=b"x")   # service: no body
    with pytest.raises(ValueError):
        fl.http_get("http://svc:8099/api/cookies", {}, 1, data=b"x")                     # GET: no body
    c = FamilyLinkClient("http://svc:8099", KEY, GKEY, lambda *a, **k: pytest.fail("sent"))
    with pytest.raises(ValueError):
        c._post({"SAPISID": "x"}, f"/people/{KID}/timeLimit:update", [1], "$httpMethod=PUT")
    for bad_id in ("a/b", "", "x?y", "a b"):
        with pytest.raises(ValueError):
            c.override({"SAPISID": "x"}, KID, bad_id, 1)
        with pytest.raises(ValueError):
            c.cancel_override({"SAPISID": "x"}, KID, bad_id)


def test_exact_request_bodies():
    assert FamilyLinkClient.override_body(KID, DEV, 1) == lock_body(1)
    assert FamilyLinkClient.override_body(KID, DEV, 4) == lock_body(4)
    assert FamilyLinkClient.override_body(KID, DEV, 10, 1800) == bonus_body(1800)
    assert len(bonus_body(1800)[2][0]) == 14
    for bad in ((10, 59), (10, 86401), (10, True), (10, "600"), (10, None), (7, None), (8, None)):
        with pytest.raises(ValueError):
            FamilyLinkClient.override_body(KID, DEV, *bad)
    clock = {"t": T0.timestamp()}
    http = FakeGoogle(clock)
    c = FamilyLinkClient("http://svc:8099", KEY, GKEY, http, clock=lambda: clock["t"])
    jar = c.cookie_jar()
    oid = c.override(jar, KID, DEV, 10, 1800)
    url, body, ctype, raw = http.posts[-1]
    assert url == f"{BASE}/people/{KID}/timeLimitOverrides:batchCreate" and body == bonus_body(1800)
    assert raw == json.dumps(bonus_body(1800)).encode() and ctype == "application/json+protobuf"
    assert http.calls[-1][1]["Authorization"].startswith("SAPISIDHASH ") and oid == http.ov[DEV][0]
    assert c.cancel_override(jar, KID, oid) is True
    url, body, _, raw = http.posts[-1]
    assert url == f"{BASE}/people/{KID}/timeLimitOverride/{oid}?$httpMethod=DELETE" and body is None and raw == b""
    assert c.cancel_override(jar, KID, oid) is False                # already gone (404)
    http.echo_id = False                                            # id only in a text answer: first UUID
    assert c.override(jar, KID, DEV, 1) is None
    assert fl.find_override_id(b'["x", "0000abcd-0000-4000-8000-000000000009"]', 1, DEV) == \
        "0000abcd-0000-4000-8000-000000000009"


# -- transitions -----------------------------------------------------------------------------
def test_planning_closed_locks_open_unlocks_without_rewriting(w):
    w.r.sync_platforms()
    assert w.bodies() == [(f"/people/{KID}/timeLimitOverrides:batchCreate", lock_body(1))]
    assert w.eq()["platform_state"] == "blocked"
    assert "Phone : bloqué (planning Soir), Family Link : verrouillé" in w.events()
    for _ in range(3):
        w.r.sync_platforms()                                       # same state: nothing written again
    w.tick(10)
    w.r.sync_platforms()
    assert len(w.http.posts) == 1
    w.tick(170)                                                    # 17:50 -> 18:00, planning open
    w.tick(10)
    w.r.sync_platforms()
    assert w.bodies()[-1][1] == lock_body(4) and w.eq()["platform_state"] == "allowed"
    st = w.pv()
    assert st["wanted"] == {"state": "unlocked", "until": None} and st["read"] == "allowed" and not st["bonus_external"]
    w.tick(120)                                                    # 20:00 closed again
    w.r.sync_platforms()
    assert w.bodies()[-1][1] == lock_body(1) and len(w.http.posts) == 3


def test_extra_time_is_a_bonus_rewritten_on_plus_n_and_cancelled(w):
    w.r.sync_platforms()                                           # locked first
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()
    assert w.bodies()[-1] == (f"/people/{KID}/timeLimitOverrides:batchCreate", bonus_body(1800))
    end = T0.timestamp() + 1800
    assert w.eq()["platform_state"] == f"bonus@{int(end)}"
    first = w.http.ov[DEV][0]
    assert json.loads(w.store.settings()[rt.FL_OWN_KEY])[DEV][0][0] == first
    pv = w.pv()
    assert pv["wanted"] == {"state": "bonus", "until": end} and abs(pv["bonus_until"] - end) < 2
    assert not pv["bonus_external"]
    assert any(m.startswith("Phone : autorisé (temps additionnel jusqu'à 15:30), Family Link : bonus jusqu'à 15:30")
               for m in w.events())
    w.tick(5)
    w.r.equipment_add(w.eid, 15)                                   # +15 during the bonus: 15:45
    w.r.sync_platforms()
    assert w.bodies()[-2] == (DEL(first), None)        # old bonus cancelled
    assert w.bodies()[-1][1] == bonus_body(45 * 60 - 5 * 60)
    second = w.http.ov[DEV][0]
    w.tick(5)
    w.r.equipment_cancel(w.eid)                                    # « Revenir au planning »: closed
    w.r.sync_platforms()
    assert w.bodies()[-2] == (DEL(second), None)
    assert w.bodies()[-1][1] == lock_body(1) and w.eq()["platform_state"] == "blocked"
    assert rt.FL_OWN_KEY not in w.store.settings()                 # nothing of ours left running
    assert len(w.http.posts) == 6


def test_cancel_while_the_planning_is_open_unlocks(w):
    w.clock["t"] = T0.replace(hour=18, minute=30).timestamp()
    w.man.read()
    w.r.equipment_add(w.eid, 60)
    w.r.sync_platforms()
    oid = w.http.ov[DEV][0]
    w.r.equipment_cancel(w.eid)
    w.r.sync_platforms()
    assert w.bodies()[-2:] == [(DEL(oid), None),
                               (f"/people/{KID}/timeLimitOverrides:batchCreate", lock_body(4))]


def test_end_of_the_timer_goes_back_to_the_planning(w):
    w.r.equipment_add(w.eid, 15)
    w.r.sync_platforms()
    assert w.bodies() == [(f"/people/{KID}/timeLimitOverrides:batchCreate", bonus_body(900))]
    w.tick(16)                                                     # bonus over at Google and on the timer
    w.r.sync_platforms()
    assert w.bodies()[-1][1] == lock_body(1) and len(w.http.posts) == 2          # nothing to cancel any more
    assert "Phone : fin du temps additionnel, retour au planning" in w.events()
    assert w.eq()["timer_until"] is None and w.eq()["platform_state"] == "blocked"


def test_bonus_goes_on_after_midnight_and_is_written_again_once_if_dropped(w):
    eid = w.r.save_equipment(w.eid, {"name": "Phone", "platform": "familylink", "profile_id": None,
                                     "macs": [PHONE_MAC], "fl_child_id": KID, "fl_device_id": DEV})["id"]
    w.clock["t"] = T0.replace(hour=23, minute=30).timestamp()
    w.man.read()
    w.r.equipment_add(eid, 120)                                    # until 01:30
    w.r.sync_platforms()
    assert w.bodies()[-1][1] == bonus_body(7200)
    n = len(w.http.posts)
    w.http.ov[DEV] = [None, None, 1, DEV]                           # bonus gone the same day: left alone
    w.tick(10)
    w.tick(1)
    w.r.sync_platforms()
    assert len(w.http.posts) == n
    w.tick(24)                                                     # 00:05, still locked, no bonus
    w.r.sync_platforms()
    assert w.bodies()[-1][1] == bonus_body(85 * 60)                # time left on the timer
    assert any(m.endswith("(reposé après minuit)") for m in w.events())
    n = len(w.http.posts)
    w.http.ov[DEV] = [None, None, 1, DEV]
    w.tick(10)
    w.r.sync_platforms()
    assert len(w.http.posts) == n                                  # once per day, not a loop


# -- ENFORCE, errors, generation -----------------------------------------------------------------
def test_enforce_off_writes_nothing_and_dry_journals_once_per_state(w):
    w.r.enforcer.mode = "off"
    for _ in range(3):
        w.r.sync_platforms()
    assert w.http.posts == [] and not any("simulation" in m for m in w.events())
    w.r.enforcer.mode = "dry"
    for _ in range(3):
        w.r.sync_platforms()
    sims = [m for m in w.events() if m.startswith("simulation")]
    assert sims == ["simulation : Phone : écrirait bloqué (planning Soir), Family Link : verrouillé"]
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()
    w.r.sync_platforms()
    sims = [m for m in w.events() if m.startswith("simulation")]
    assert len(sims) == 2 and sims[0].endswith("Family Link : bonus jusqu'à 15:30")
    assert w.http.posts == [] and w.eq()["platform_state"] is None


def test_401_on_a_write_stops_every_google_call(w):
    w.http.post_status = 401
    w.r.sync_platforms()
    assert len(w.http.posts) == 1 and w.man.status()["state"] == "expired"
    assert any("écriture Family Link refusée (session Google expirée (HTTP 401), à refaire)" in m for m in w.events())
    gets = len(w.http.gets())
    for _ in range(3):
        w.tick(61)
        w.r.sync_platforms()
    assert len(w.http.posts) == 1 and len(w.http.gets()) == gets   # neither read nor written again
    pv = w.pv()
    assert not pv["healthy"] and "session Google expirée" in pv["error"]


def test_403_on_a_write_waits_5_15_then_60_min(w):
    w.http.post_status = 403
    w.r.sync_platforms()
    w.r.sync_platforms()
    assert len(w.http.posts) == 1
    times = []
    for _ in range(14):                                            # 140 min, one sync every 10 min
        w.tick(5)
        w.r.sync_platforms()
        w.tick(5)
        w.r.sync_platforms()
        times.append(len(w.http.posts))
    assert times[0] == 2 and times[1] == 3 and times[6] == 3 and times[7] == 4    # +5, +15, +60 min
    errs = [m for m in w.events() if "refusée" in m]
    assert len(errs) == 1 and "accès refusé (HTTP 403)" in errs[0] and "nouvel essai dans 5 min" in errs[0]
    assert w.man.status()["state"] == "ok"                          # the session is not taken as dead
    w.http.post_status = 200
    w.r.equipment_add(w.eid, 30)                                   # a gesture is sent at once
    w.r.sync_platforms()
    assert w.bodies()[-1][1] == bonus_body(1800)


def test_a_gesture_during_the_write_is_not_lost(w):
    w.r.sync_platforms()
    w.r.equipment_add(w.eid, 30)
    w.http.on_post = lambda url, body: w.r.equipment_add(w.eid, 15)    # +15 while the bonus is sent
    w.r.sync_platforms()
    assert w.eq()["platform_state"] is None and w.r._wake.is_set()
    w.r.sync_platforms()
    assert w.bodies()[-2][0].startswith(f"/people/{KID}/timeLimitOverride/")      # the 30 min bonus cancelled
    assert w.bodies()[-1][1] == bonus_body(45 * 60)
    assert w.eq()["platform_state"] == f"bonus@{int(T0.timestamp() + 45 * 60)}"


def test_unconfirmed_write_is_retried_with_the_refusal_delays(w):
    w.http.inert = True                                            # 200 but nothing applied (HAFamilyLink #141)
    w.r.sync_platforms()
    assert len(w.http.posts) == 1 and w.eq()["platform_state"] is None
    assert any("non confirmée par la relecture, état lu : déverrouillé" in m for m in w.events())
    w.r.sync_platforms()
    assert len(w.http.posts) == 1
    w.tick(5)
    w.r.sync_platforms()
    assert len(w.http.posts) == 2


def test_lock_reasserted_at_most_every_15_min_never_over_a_bonus(w):
    w.r.sync_platforms()
    w.http.ov[DEV] = [None, None, 4, DEV]                           # unlocked in the Family Link app
    w.tick(5)
    w.r.sync_platforms()
    assert len(w.http.posts) == 1
    w.tick(10)
    w.r.sync_platforms()
    assert w.bodies()[-1][1] == lock_body(1) and len(w.http.posts) == 2
    assert any("Phone : ré-application : blocage rétabli (état lu : allowed)" in m for m in w.events())
    w.http.ov[DEV] = [None, None, 4, DEV]
    w.tick(1)
    w.r.sync_platforms()
    assert len(w.http.posts) == 2                                  # bounded: 15 min since the last write
    w.http.ov[DEV] = ext_bonus(OTHER, w.clock, minutes_ago=0, seconds=3600)
    w.tick(20)
    w.r.sync_platforms()
    assert len(w.http.posts) == 2                                  # a bonus is never locked over


def test_bonus_posted_in_the_family_link_app_is_left_alone(w):
    w.http.ov[DEV] = ext_bonus(OTHER, w.clock)                      # 30 min bonus posted 5 min ago
    w.man.read()
    for _ in range(3):
        w.r.sync_platforms()
    assert w.http.posts == []
    assert [m for m in w.events() if "hors pc-home" in m] == \
        ["Phone : bonus Family Link posé hors pc-home jusqu'à 15:25, laissé tel quel"]
    pv = w.pv()
    assert pv["bonus_external"] and pv["read"] == "allowed"
    w.r.equipment_add(w.eid, 60)                                   # pc-home time while it runs: still left alone
    w.r.sync_platforms()
    assert w.http.posts == []
    w.tick(26)                                                     # its end: pc-home writes its own state
    w.r.sync_platforms()
    assert w.bodies() == [(f"/people/{KID}/timeLimitOverrides:batchCreate", bonus_body(34 * 60))]


def test_bonus_of_the_dedicated_account_counts_as_ours(w):
    w.http.ov[DEV] = ext_bonus(ME, w.clock)                         # posted by pc-home before a restart
    w.man.read()
    w.r.sync_platforms()
    assert w.bodies() == [(DEL("ext-bonus-0001"), None),
                          (f"/people/{KID}/timeLimitOverrides:batchCreate", lock_body(1))]


def test_bonus_id_taken_from_the_reading_when_the_answer_has_none(w):
    w.http.echo_id = False
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()
    oid = w.http.ov[DEV][0]
    assert json.loads(w.store.settings()[rt.FL_OWN_KEY])[DEV][0][0] == oid
    w.r.equipment_cancel(w.eid)
    w.r.sync_platforms()
    assert (DEL(oid), None) in w.bodies()


def test_no_write_while_the_reading_is_stale_or_unknown(w):
    w.clock["t"] += fl.FRESH_S + 1                                  # reading too old
    w.r.sync_platforms()
    assert w.http.posts == []
    w.man.read()
    w.r.sync_platforms()
    assert len(w.http.posts) == 1


# -- settings page: Family Link rules still on, calls per transition -----------------------------
def test_rules_still_on_in_family_link_are_reported(w):
    w.http.rows[DEV] = [DAILY0, (27, bed())]
    w.man.read()
    devs = {d["id"]: d for d in w.r.public()["familylink"]["status"]["children"][0]["devices"]}
    assert devs[DEV]["rules"] == {"daily_limit_min": 0, "bedtime": "19:00-10:00", "school": None}
    assert devs[DEV2]["rules"] == {"daily_limit_min": None, "bedtime": None, "school": None}
    assert all(not p["read_only"] for p in w.r.public()["platforms"])


def test_google_calls_per_transition(w):
    g0, p0 = len(w.http.gets()), len(w.http.posts)
    w.r.sync_platforms()                                           # lock: 1 POST + 1 reading of 1 child
    assert (len(w.http.posts) - p0, len(w.http.gets()) - g0) == (1, 1)
    g0 = len(w.http.gets())
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()                                           # bonus: 1 POST + 1 reading
    assert (len(w.http.posts) - p0, len(w.http.gets()) - g0) == (2, 1)
    g0 = len(w.http.gets())
    w.r.equipment_cancel(w.eid)
    w.r.sync_platforms()                                           # cancel + lock: 2 POST + 1 reading
    assert (len(w.http.posts) - p0, len(w.http.gets()) - g0) == (4, 1)
