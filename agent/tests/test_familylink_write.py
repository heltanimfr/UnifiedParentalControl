"""Family Link writes (0.23.1): pc-home overrides whatever Family Link holds. Allowed = a bonus up
to the end of the allowed range; blocked = every bonus and unlock cancelled, then a lock; each write
confirmed by its own record in the day's overrides (GET timeLimit). Google is simulated: FakeGoogle
keeps the day's overrides, can run a Family Link bedtime, hide an override from the lists (as on
2026-11-28) and tells what the phone really does. Nothing is ever sent to Google. All names and
ids are made up."""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from pchome_agent import familylink as fl
from pchome_agent import runtime as rt
from pchome_agent.api import Ctx
from pchome_agent.config import Config
from pchome_agent.familylink import (FamilyLinkClient, FamilyLinkManager, google_write_allowed,
                                     parse_overrides)
from pchome_agent.profiles import Profile, Window
from pchome_agent.runtime import Runtime
from pchome_agent.store.db import Store
from test_familylink import DEV, DEV2, FLENV, KEY, GKEY, KID, PHONE_MAC, TZ, FakeHttp, bed, block
from test_models_activity import hosts
from test_runtime import FakeClient, FakeEnforcer, FakeNintendo

T0 = datetime(2026, 11, 28, 15, 0, tzinfo=TZ)        # Saturday 15:00, planning « Soir » 18:00-20:00 closed
BASE = fl.GOOGLE_BASE
ME, OTHER = "parent-2", "parent-1"                    # signed-in (dedicated) parent, the other parent
M = rt.FL_MARGIN_S


class FakeGoogle(FakeHttp):
    """The day's overrides of every device (records as GET timeLimit lists them), the most recent
    one at [0] of appliedTimeLimits. hidden: codes Google applies to the phone but never lists."""

    def __init__(self, clock):
        super().__init__()
        self.clock, self.recs, self.phone_only = clock, [], []
        self.bedtime = False                                       # Family Link bedtime 19:00-10:00 every day
        self.hidden, self.post_status, self.inert, self.echo_id, self.on_post, self.n = set(), 200, False, True, None, 0
        self.sticky = set()                                        # DELETE answers 200 but the record stays listed
        self.posts: list[tuple[str, object, str | None, bytes]] = []

    def gets(self, part=""):
        return [u for m, u in self.methods if m == "GET" and u.startswith(BASE) and part in u]

    def rec(self, code, dev=DEV, by=ME, minutes_ago=0, seconds=None, oid=None):
        self.n += 1
        r = [oid or f"{self.n:08x}-0000-4000-8000-000000000000", str(int((self.clock["t"] - minutes_ago * 60) * 1000)),
             code, dev, "", None, None, None, by]
        if code == 10:
            r += [None] * 4 + [[[str(seconds)]]]
        return r

    def mine(self, dev=DEV):
        return [r for r in self.recs + self.phone_only if r[3] == dev]

    def phone_locked(self, dev=DEV):
        """What the phone does (model): the most recent running override wins (a bonus opens,
        1/7 lock, 3/4 unlock), else the Family Link bedtime."""
        now = self.clock["t"]
        for r in sorted(self.mine(dev), key=lambda r: int(r[1]), reverse=True):
            if r[2] == 10:
                if int(r[1]) / 1000 + int(r[13][0][0]) > now:
                    return False
            elif r[2] in (1, 3, 4, 7):
                return r[2] in (1, 7)
        h = datetime.fromtimestamp(now, TZ).hour
        return self.bedtime and (h >= 19 or h < 10)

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
            if url.endswith(":batchCreate"):
                item = body[2][0]
                r = self.rec(item[2], item[3], seconds=item[13][0][0] if item[2] == 10 else None)
                if not self.inert:
                    (self.phone_only if item[2] in self.hidden else self.recs).append(r)
                return 200, json.dumps([[r]] if self.echo_id else [[]]).encode()
            oid = url.split("/timeLimitOverride/")[1].split("?")[0]
            if oid in self.sticky:
                return 200, b"[]"
            for lst in (self.recs, self.phone_only):
                for r in list(lst):
                    if r[0] == oid:
                        lst.remove(r)
                        return 200, b"[]"
            return 404, b"{}"
        if url.startswith(BASE) and "/timeLimit?" in url:
            if self.google_status != 200:
                return super().__call__(url, headers, timeout, method)
            self.calls.append((url, dict(headers)))
            self.methods.append((method, url))
            school = ["sch-1", "1", 9, "", "", None, None, None, OTHER, None, None, None, [2, [8, 0], [15, 0], None, [6, "x"]]]
            return 200, json.dumps([[None], [None, None, self.recs + [school]]]).encode()
        if "/appliedTimeLimits" in url:
            rows = [(27, bed())] if self.bedtime else []
            blocks = []
            for d in (DEV, DEV2):
                rs = sorted((r for r in self.recs if r[3] == d), key=lambda r: int(r[1]))
                blocks.append(block(dev=d, override=rs[-1] if rs else None, rows=rows))
            self.applied = [None, blocks]
        return super().__call__(url, headers, timeout, method)


def lock_body(action):
    return [None, KID, [[None, None, action, DEV]], [1]]


def bonus_body(seconds):
    return [None, KID, [[None, None, 10, DEV, None, None, None, None, None, None, None, None, None,
                         [[str(seconds), 0]]]], [1]]


def DEL(oid):
    return f"/people/{KID}/timeLimitOverride/{oid}?$httpMethod=DELETE"


CREATE = f"/people/{KID}/timeLimitOverrides:batchCreate"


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
    r._fl_open_s = r._fl_block_s = 0                               # sequence tested apart (0.23.2)
    r._fl_mode = "planning"                                        # FL_WIFI=familylink tested apart (0.23.6)
    r.update_familylink("http://svc:8099", KEY, "")
    man.read()
    pid = store.save_profile(Profile(0, "Soir", False, tuple(Window(d, 18 * 60, 20 * 60) for d in range(7))))
    eid = r.save_equipment(0, {"name": "Phone", "platform": "familylink", "profile_id": pid, "macs": [PHONE_MAC],
                               "fl_child_id": KID, "fl_device_id": DEV})["id"]

    class W:
        pass
    x = W()
    x.r, x.store, x.http, x.clock, x.eid, x.man, x.pid = r, store, http, clock, eid, man, pid

    def tick(minutes):                     # time passes, Family Link read again (as the thread does)
        clock["t"] += minutes * 60
        man.read()
    x.tick = tick
    x.bodies = lambda: [(u.replace(BASE, ""), b) for u, b, _, _ in http.posts]
    x.eq = lambda: store.equipment(eid)
    x.pv = lambda: next(e for e in r.equipment_status() if e["id"] == eid)["platform_view"]
    x.events = lambda: [e["message"] for e in store.events()]
    x.at = lambda h, m=0: clock.__setitem__("t", T0.replace(hour=h, minute=m).timestamp()) or man.read()
    return x


# -- allow list, bodies, parsing ---------------------------------------------------------------
def test_write_allow_list_is_explicit():
    ok = [f"{BASE}/people/{KID}/timeLimitOverrides:batchCreate",
          f"{BASE}/people/{KID}/timeLimitOverride/0000aaaa-0000-4000-8000-000000000001?$httpMethod=DELETE"]
    bad = [f"{BASE}/people/{KID}/timeLimit:update?$httpMethod=PUT",
           f"{BASE}/people/{KID}/apps:updateRestrictions",
           f"{BASE}/people/settingResources:performAction",
           f"{BASE}/people/{KID}/timeLimitOverrides:batchCreate?x=1",
           f"{BASE}/people/{KID}/timeLimitOverride/abc",
           f"{BASE}/people/{KID}/timeLimitOverride/abc?$httpMethod=DELETE&x=1",
           f"{BASE}/people/{KID}/timeLimitOverride/abc?$httpMethod=PUT",
           f"{BASE}/people/{KID}/timeLimitOverrides:batchCreate#f",
           f"{BASE}/people/../families/timeLimitOverrides:batchCreate",
           f"{BASE}/people/a/b/timeLimitOverrides:batchCreate",
           f"{BASE}/people/{KID}/timeLimit",
           BASE.replace("https://", "http://") + f"/people/{KID}/timeLimitOverrides:batchCreate",
           BASE.replace("clients6.google.com", "clients6.google.com.evil.example") + f"/people/{KID}/timeLimitOverrides:batchCreate",
           BASE.replace(".com/", ".com:8443/") + f"/people/{KID}/timeLimitOverrides:batchCreate",
           f"{BASE}/families/mine/members"]
    assert all(google_write_allowed(u) for u in ok)
    assert not any(google_write_allowed(u) for u in bad)
    for u in bad:
        if fl.is_google(u):
            with pytest.raises(ValueError):
                fl.http_get(u, {}, 1, method="POST", data=b"[]")
    with pytest.raises(ValueError):
        fl.http_get("http://svc:8099/api/auth/start", {}, 1, method="POST", data=b"x")
    with pytest.raises(ValueError):
        fl.http_get("http://svc:8099/api/cookies", {}, 1, data=b"x")
    c = FamilyLinkClient("http://svc:8099", KEY, GKEY, lambda *a, **k: pytest.fail("sent"))
    with pytest.raises(ValueError):
        c._post({"SAPISID": "x"}, f"/people/{KID}/timeLimit:update", [1], "$httpMethod=PUT")
    for bad_id in ("a/b", "", "x?y", "a b"):
        with pytest.raises(ValueError):
            c.override({"SAPISID": "x"}, KID, bad_id, 1)
        with pytest.raises(ValueError):
            c.cancel_override({"SAPISID": "x"}, KID, bad_id)


def test_exact_request_bodies_and_override_list():
    assert FamilyLinkClient.override_body(KID, DEV, 1) == lock_body(1)
    assert FamilyLinkClient.override_body(KID, DEV, 10, 1800) == bonus_body(1800)
    for bad in ((10, 59), (10, 86401), (10, True), (10, "600"), (10, None), (7, None), (8, None)):
        with pytest.raises(ValueError):
            FamilyLinkClient.override_body(KID, DEV, *bad)
    clock = {"t": T0.timestamp()}
    http = FakeGoogle(clock)
    c = FamilyLinkClient("http://svc:8099", KEY, GKEY, http, clock=lambda: clock["t"])
    jar = c.cookie_jar()
    oid = c.override(jar, KID, DEV, 10, 1800)
    url, body, ctype, raw = http.posts[-1]
    assert url == BASE + CREATE and raw == json.dumps(bonus_body(1800)).encode()
    assert ctype == "application/json+protobuf" and oid == http.recs[-1][0]
    recs = parse_overrides(c.time_limit(jar, KID), DEV)
    assert http.gets()[-1] == (f"{BASE}/people/{KID}/timeLimit?capabilities=TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME"
                               "&timeLimitKey.type=SUPERVISED_DEVICES")
    assert [(r["id"], r["code"], r["by"], r["end"]) for r in recs] == [(oid, 10, ME, T0.timestamp() + 1800)]
    assert c.cancel_override(jar, KID, oid) is True and http.posts[-1][0] == BASE + DEL(oid) and http.posts[-1][3] == b""
    assert c.cancel_override(jar, KID, oid) is False                # already gone (404)
    http.echo_id = False                                            # no record in the answer: no guess
    assert c.override(jar, KID, DEV, 1) is None
    assert fl.find_override_id(b'["0000abcd-0000-4000-8000-000000000009"]', 1, DEV) is None
    assert parse_overrides([None, [None, None, [["x", "5", 1, DEV2], ["y", "bad", 1, DEV], ["z", "7", 4, DEV]]]],
                           DEV)[0]["id"] == "z"
    with pytest.raises(fl.FamilyLinkError):
        parse_overrides({}, DEV)


# -- the phone follows pc-home ------------------------------------------------------------------
def test_closed_locks_open_gives_a_bonus_up_to_the_end_of_the_range(w):
    w.r.sync_platforms()
    assert w.bodies() == [(CREATE, lock_body(1))] and w.eq()["platform_state"] == "blocked"
    assert w.http.phone_locked()
    trace = [m for m in w.events() if "écriture Family Link : action 1" in m]
    assert trace and f"override {w.http.recs[-1][0]}" in trace[0] and "confirmation : override lu" in trace[0]
    for _ in range(3):
        w.r.sync_platforms()
    assert len(w.http.posts) == 1
    lock_id = w.http.recs[0][0]
    w.at(18, 0)                                                    # planning open until 20:00
    w.r.sync_platforms()
    assert w.bodies()[1:] == [(CREATE, bonus_body(2 * 3600 + M)), (DEL(lock_id), None)]   # bonus first, then the lock
    assert not w.http.phone_locked() and w.eq()["platform_state"] == f"bonus@{int(T0.replace(hour=20).timestamp())}"
    pv = w.pv()
    assert pv["wanted"]["state"] == "bonus" and pv["wanted"]["until"] == T0.replace(hour=20).timestamp()
    bonus_id = json.loads(w.store.settings()[rt.FL_OWN_KEY])[DEV][-1][0]
    w.at(20, 0)
    w.r.sync_platforms()
    assert w.bodies()[-2:] == [(DEL(bonus_id), None), (CREATE, lock_body(1))] and w.http.phone_locked()


def test_bedtime_does_not_open_or_hide_anything(w):
    """Incident of 2026-11-28: bedtime on in Family Link, the read « locked » means nothing."""
    w.http.bedtime = True
    w.at(21, 50)
    w.http.phone_only.append(w.http.rec(4))                         # the 0.23.0 unlock, never listed
    assert not w.http.phone_locked() and w.pv()["locked"]          # phone open, reading says locked
    w.clock["t"] += 1
    w.r.sync_platforms()                                           # wanted blocked: written anyway
    assert w.bodies() == [(CREATE, lock_body(1))] and w.http.phone_locked()
    w.r.save_equipment(w.eid, {"name": "Phone", "platform": "familylink", "profile_id": w.store.closed_id() and None,
                               "macs": [PHONE_MAC], "fl_child_id": KID, "fl_device_id": DEV})
    w.r.equipment_add(w.eid, 30)                                   # allowed during bedtime: a bonus opens it
    w.r.sync_platforms()
    assert w.bodies()[-2][1] == bonus_body(1800 + M) and not w.http.phone_locked()


def test_unconfirmed_bonus_is_retried_with_bounded_delays(w):
    w.at(18, 0)
    w.http.inert = True                                            # 200, never applied nor listed
    w.r.sync_platforms()
    assert len(w.http.posts) == 1 and w.eq()["platform_state"] is None
    assert any("non confirmée par la relecture (override absent de la liste)" in m for m in w.events())
    counts = []
    for _ in range(10):                                            # 100 min, one sync every 5 min
        w.tick(5)
        w.r.sync_platforms()
        w.tick(5)
        w.r.sync_platforms()
        counts.append(len([p for p in w.http.posts if p[0].endswith(":batchCreate")]))
    assert counts[0] == 2 and counts[1] == 3 and counts[6] == 3 and counts[7] == 4   # +5, +15, then hourly


def test_lock_not_listed_is_accepted_when_nothing_contrary_is_read(w):
    """I2: during a bedtime Google applied our lock without listing it (2026-11-28)."""
    w.http.bedtime = True
    w.at(21, 0)
    w.http.hidden = {1}
    w.r.sync_platforms()
    assert len(w.http.posts) == 1 and w.eq()["platform_state"] == "blocked" and w.http.phone_locked()
    pv = w.pv()
    assert pv["lock_unlisted"] and pv["error"] is None
    assert any("confirmation : verrouillé (verrou non listé par Google)" in m for m in w.events())
    for _ in range(4):                                             # nothing contrary: no rewrite
        w.tick(15)
        w.r.sync_platforms()
    assert len(w.http.posts) == 1
    w.clock["t"] += 1
    unlock = w.http.rec(3, by=OTHER)
    w.http.recs.append(unlock)                                     # a contrary is read: written again
    w.tick(15)
    w.r.sync_platforms()
    assert w.bodies()[-2:] == [(DEL(unlock[0]), None), (CREATE, lock_body(1))] and w.http.phone_locked()


def test_lock_rewrites_are_capped_per_blocked_range(w):
    """I2: « pc-home lock missing » alone rewrites at most FL_LOCK_MAX locks per blocked range."""
    w.r.sync_platforms()
    for _ in range(6):
        w.http.recs.clear()                                        # Google lists nothing any more
        w.tick(15)
        w.r.sync_platforms()
    assert len(w.http.posts) == rt.FL_LOCK_MAX
    w.r.equipment_add(w.eid, 15)                                   # a new range: the count starts again
    w.r.sync_platforms()
    w.r.equipment_cancel(w.eid)
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1))


def test_opening_cancels_our_unlisted_locks(w):
    """I1: our lock kept on the phone but never listed is cancelled once the bonus is posted."""
    w.http.bedtime = True
    w.at(21, 0)
    w.http.hidden = {1}
    w.r.sync_platforms()
    lock_id = w.http.phone_only[-1][0]
    w.clock["t"] += 1
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()
    assert w.bodies()[-2:] == [(CREATE, bonus_body(1800 + M)), (DEL(lock_id), None)]
    assert not w.http.phone_only and not w.http.phone_locked()


def test_midnight_forces_a_check(w):
    """I3: a check right after midnight, even within 15 min of the previous one."""
    w.r.set_equipment_profile(w.eid, None)
    w.at(23, 50)
    w.r.equipment_add(w.eid, 60)                                   # until 00:50
    w.r.sync_platforms()
    n = len(w.http.posts)
    w.tick(8)                                                      # 23:58: no check yet
    w.r.sync_platforms()
    assert len(w.http.posts) == n
    w.http.recs.clear()                                            # the new day's list starts empty
    w.clock["t"] += 160                                            # 00:00:40, 10 min 40 s after the last check
    w.man.read()
    w.r.sync_platforms()
    assert len(w.http.posts) > n and w.bodies()[n][1][2][0][2] == 10


def test_cancelled_override_still_listed_is_not_running(w):
    """I4: Google keeps listing a bonus pc-home cancelled: not counted again."""
    w.r.sync_platforms()
    ext = w.http.rec(10, by=OTHER, seconds=3600)
    w.http.recs.append(ext)
    w.http.sticky.add(ext[0])                                      # DELETE answers 200, the record stays
    w.tick(15)
    w.r.sync_platforms()
    assert w.bodies()[-2:] == [(DEL(ext[0]), None), (CREATE, lock_body(1))]
    n = len(w.http.posts)
    for _ in range(3):
        w.tick(15)
        w.r.sync_platforms()
    assert len(w.http.posts) == n                                  # no rewrite every 15 min


def test_a_successful_call_ends_the_refusal_steps(w):
    """M7: 403, then a write that goes through, then 403 again: 5 min again, not 15."""
    w.http.post_status = 403
    w.r.sync_platforms()
    w.http.post_status = 200
    w.tick(5)
    w.r.sync_platforms()
    assert w.eq()["platform_state"] == "blocked"
    w.http.post_status = 403
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()
    assert "nouvel essai dans 5 min" in w.man.status()["error"]


def test_unconfirmed_write_forgets_the_state_so_the_next_state_is_written(w):
    w.r.sync_platforms()                                           # blocked, confirmed
    w.http.inert = True                                            # 200, nothing applied
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()
    assert w.eq()["platform_state"] is None                        # E5: not left at « blocked »
    w.http.inert = False
    w.r.equipment_cancel(w.eid)                                    # back to blocked: written at once
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.eq()["platform_state"] == "blocked"


def test_reading_impossible_after_a_write_is_not_a_success(w):
    real = w.man.overrides
    calls = {"n": 0}

    def flaky(child, dev):
        calls["n"] += 1
        if calls["n"] > 1:
            raise fl.FamilyLinkError("Google : HTTP 500")
        return real(child, dev)
    w.man.overrides = flaky
    w.r.sync_platforms()
    assert len(w.http.posts) == 1 and w.eq()["platform_state"] is None
    assert any("relecture impossible : Google : HTTP 500" in m for m in w.events())


def test_app_bonus_while_blocked_is_cancelled_then_locked(w):
    w.r.sync_platforms()
    ext = w.http.rec(10, by=OTHER, seconds=1800)
    w.http.recs.append(ext)                                        # +30 min given in the Family Link app
    w.tick(5)
    w.r.sync_platforms()
    assert len(w.http.posts) == 1                                  # checked every 15 min, not every round
    w.tick(10)
    w.r.sync_platforms()
    assert w.bodies()[-2:] == [(DEL(ext[0]), None), (CREATE, lock_body(1))] and w.http.phone_locked()
    assert any("1 annulé(s) dont 1 hors pc-home" in m for m in w.events())
    assert any("ré-application Family Link (bonus actif) : verrouillé" in m for m in w.events())
    w.tick(1)
    w.r.sync_platforms()
    assert len(w.http.posts) == 3                                  # bounded: one check per 15 min


def test_app_unlock_and_app_lock_are_overridden(w):
    w.r.sync_platforms()
    w.clock["t"] += 1
    unlock = w.http.rec(3, by=OTHER)
    w.http.recs.append(unlock)                                     # « Déverrouiller » in the app
    assert not w.http.phone_locked()
    w.tick(15)
    w.r.sync_platforms()
    assert w.bodies()[-2:] == [(DEL(unlock[0]), None), (CREATE, lock_body(1))] and w.http.phone_locked()
    w.at(18, 30)
    w.r.sync_platforms()                                           # planning open: bonus
    w.clock["t"] += 1
    applock = w.http.rec(1, by=OTHER)
    w.http.recs.append(applock)                                    # locked in the app during an allowed range
    assert w.http.phone_locked()
    w.tick(15)
    w.r.sync_platforms()
    assert w.bodies()[-3] == (CREATE, bonus_body(int(T0.replace(hour=20).timestamp() - w.clock["t"]) + M))
    assert (DEL(applock[0]), None) in w.bodies()[-2:] and not w.http.phone_locked()   # + our previous bonus


def test_plus_n_during_a_bonus_creates_first_then_cancels(w):
    ext = w.http.rec(10, by=OTHER, seconds=3600)
    w.http.recs.append(ext)
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()
    first = json.loads(w.store.settings()[rt.FL_OWN_KEY])[DEV][-1][0]
    assert w.bodies() == [(CREATE, bonus_body(1800 + M)), (DEL(ext[0]), None)]   # the app's bonus replaced
    w.tick(5)
    w.r.equipment_add(w.eid, 15)
    w.r.sync_platforms()
    assert w.bodies()[-2:] == [(CREATE, bonus_body(40 * 60 + M)), (DEL(first), None)]
    assert not w.http.phone_locked()
    w.tick(5)
    w.r.equipment_cancel(w.eid)                                    # « Revenir au planning »: closed
    w.r.sync_platforms()
    second = w.http.posts[-2][0]
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.bodies()[-2][0].startswith(f"/people/{KID}/timeLimitOverride/")
    assert w.http.phone_locked() and second


def test_end_of_the_timer_goes_back_to_the_planning(w):
    w.r.equipment_add(w.eid, 15)
    w.r.sync_platforms()
    w.tick(16)
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.http.phone_locked()
    assert "Phone : fin du temps additionnel, retour au planning" in w.events()


def test_family_link_range_change_does_not_matter(w):
    """A bedtime that starts during a pc-home allowed range: the bonus keeps the phone open."""
    w.at(18, 30)
    w.r.sync_platforms()
    w.http.bedtime = True
    w.at(19, 30)
    w.r.sync_platforms()
    assert not w.http.phone_locked() and len(w.http.posts) == 1


def test_open_ended_range_bonus_renewed_before_its_end(w):
    free = w.store.save_profile(Profile(0, "Libre", True, ()))
    w.r.set_equipment_profile(w.eid, free)
    w.r.sync_platforms()
    assert w.bodies() == [(CREATE, bonus_body(fl.BONUS_MAX_S))]    # 24 h (range end - margin + margin)
    for _ in range(22):
        w.tick(60)
        w.r.sync_platforms()
    n = len(w.http.posts)
    w.tick(60)                                                     # 1 h left: renewed
    w.r.sync_platforms()
    assert len(w.http.posts) == n + 2 and w.bodies()[-2][1][2][0][2] == 10
    assert not w.http.phone_locked()


def test_after_midnight_a_missing_bonus_is_written_again(w):
    w.r.set_equipment_profile(w.eid, None)                         # closed all day
    w.at(23, 30)
    w.r.equipment_add(w.eid, 120)                                  # until 01:30
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, bonus_body(7200 + M))
    old = w.http.recs[-1][0]
    w.tick(35)                                                     # 00:05: new day, the list starts empty
    w.http.recs.clear()
    w.http.phone_only.clear()
    w.man.read()
    w.r.sync_platforms()
    assert w.bodies()[-2:] == [(CREATE, bonus_body(85 * 60 + M)), (DEL(old), None)] and not w.http.phone_locked()
    n = len(w.http.posts)
    w.tick(16)
    w.r.sync_platforms()
    assert len(w.http.posts) == n                                  # our bonus is listed: nothing more


# -- ENFORCE, errors, generation -----------------------------------------------------------------
def test_enforce_off_writes_nothing_and_dry_journals_once_per_state(w):
    w.r.enforcer.mode = "off"
    for _ in range(3):
        w.r.sync_platforms()
    assert w.http.posts == [] and not w.http.gets("/timeLimit?")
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
    assert w.http.posts == [] and not w.http.gets("/timeLimit?") and w.eq()["platform_state"] is None


def test_401_on_a_write_stops_every_google_call(w):
    w.http.post_status = 401
    w.r.sync_platforms()
    assert len(w.http.posts) == 1 and w.man.status()["state"] == "expired"
    gets = len(w.http.gets())
    for _ in range(3):
        w.tick(61)
        w.r.sync_platforms()
    assert len(w.http.posts) == 1 and len(w.http.gets()) == gets
    assert "session Google expirée" in w.pv()["error"]


def test_403_on_a_write_shares_the_refusal_delay(w):
    w.http.post_status = 403
    w.r.sync_platforms()
    assert len(w.http.posts) == 1 and "nouvel essai dans 5 min" in w.man.status()["error"]
    gets = len(w.http.gets())
    w.clock["t"] += 60
    w.man.read()                                                   # the reader waits too
    w.r.sync_platforms()
    assert len(w.http.gets()) == gets and len(w.http.posts) == 1
    w.http.post_status = 200
    w.tick(5)
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.eq()["platform_state"] == "blocked"


def test_a_gesture_during_the_write_is_not_lost(w):
    w.r.sync_platforms()
    w.r.equipment_add(w.eid, 30)
    w.http.on_post = lambda url, body: w.r.equipment_add(w.eid, 15)
    w.r.sync_platforms()
    assert w.eq()["platform_state"] is None and w.r._wake.is_set()
    w.r.sync_platforms()
    assert w.bodies()[-2] == (CREATE, bonus_body(45 * 60 + M))
    assert w.eq()["platform_state"] == f"bonus@{int(T0.timestamp() + 45 * 60)}"


def test_bonus_id_taken_from_the_list_when_the_answer_has_none(w):
    w.http.echo_id = False
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()
    oid = w.http.recs[-1][0]
    assert json.loads(w.store.settings()[rt.FL_OWN_KEY])[DEV][-1][0] == oid
    assert any(f"override {oid} (id lu dans la liste)" in m for m in w.events()) and w.eq()["platform_state"]
    w.r.equipment_cancel(w.eid)
    w.r.sync_platforms()
    assert (DEL(oid), None) in w.bodies()


def test_no_write_while_the_reading_is_stale(w):
    w.clock["t"] += fl.FRESH_S + 1
    w.r.sync_platforms()
    assert w.http.posts == []
    w.man.read()
    w.r.sync_platforms()
    assert len(w.http.posts) == 1


# -- settings page, calls ------------------------------------------------------------------------
def test_rules_still_on_in_family_link_are_reported(w):
    w.http.bedtime = True
    w.man.read()
    devs = {d["id"]: d for d in w.r.public()["familylink"]["status"]["children"][0]["devices"]}
    assert devs[DEV]["rules"]["bedtime"] == "19:00-10:00"
    assert all(not p["read_only"] for p in w.r.public()["platforms"])


def test_google_calls_per_write_and_per_check(w):
    g0, p0 = len(w.http.gets()), len(w.http.posts)
    w.r.sync_platforms()          # lock: 1 GET list + 1 POST + 1 GET list (confirmation) + 1 GET per child (reading)
    assert (len(w.http.posts) - p0, len(w.http.gets()) - g0) == (1, 3)
    g0 = len(w.http.gets())
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()          # bonus: GET + POST + DELETE of the lock + GET + reading
    assert (len(w.http.posts) - p0, len(w.http.gets()) - g0) == (3, 3)
    g0 = len(w.http.gets("/timeLimit?"))
    w.tick(15)
    w.r.sync_platforms()                         # check: 1 GET list, nothing to write
    assert len(w.http.gets("/timeLimit?")) - g0 == 1 and len(w.http.posts) - p0 == 3


# -- Wi-Fi and Family Link in sequence (0.23.2) --------------------------------------------------
def seq(w):
    w.r._fl_open_s, w.r._fl_block_s = 60, 120
    w.r._fl_ph.clear()


def cut_planned(w):
    """What the box enforcer would write for the phone: True = cut."""
    from pchome_agent.enforcer import plan
    profiles = {p.id: p for p in w.store.profiles()}
    acts = plan(w.store.hosts(), profiles, w.store.assignments(), w.store.parents_id(), w.store.closed_id(),
                frozenset(), datetime.fromtimestamp(w.clock["t"], TZ), True, override=w.r.equipment_rule)
    return next(a.enable for a in acts if a.mac == PHONE_MAC)


def test_blocked_lock_first_then_wifi_cut_after_its_delay(w):
    seq(w)
    assert cut_planned(w) is False                                 # closed, but the lock goes first
    w.r.sync_platforms()
    assert w.bodies() == [(CREATE, lock_body(1))] and w.http.phone_locked()
    pv = w.pv()
    assert pv["sequence"]["kind"] == "cut" and pv["sequence"]["at"] == T0.timestamp() + 120
    assert "le temps que le téléphone reçoive le verrouillage Family Link" in w.r.equipment_rule(PHONE_MAC)[1]
    assert w.r.equipment_until(PHONE_MAC) == T0.timestamp() + 120
    w.clock["t"] += 119
    assert cut_planned(w) is False
    w.clock["t"] += 1
    assert cut_planned(w) is True and w.pv()["sequence"] is None
    assert "Phone : Wi-Fi coupé après le verrouillage Family Link" in w.events()
    w.http.recs.append(w.http.rec(3, by=OTHER))                    # re-asserted later: Wi-Fi opened first
    w.tick(15)
    n = len(w.http.posts)
    w.r.sync_platforms()
    assert len(w.http.posts) == n and cut_planned(w) is False      # relock (0.23.6): see the tests below


def test_allowed_wifi_first_then_bonus_after_its_delay(w):
    seq(w)
    w.r.sync_platforms()
    w.clock["t"] += 120
    assert cut_planned(w) is True
    w.r.equipment_add(w.eid, 30)
    assert cut_planned(w) is False                                 # Wi-Fi opened at once
    w.r.sync_platforms()
    assert len(w.http.posts) == 1                                  # no bonus yet: the phone reconnects
    assert w.pv()["sequence"] == {"kind": "bonus", "at": w.clock["t"] + 60}
    w.clock["t"] += 59
    w.man.read()
    w.r.sync_platforms()
    assert len(w.http.posts) == 1
    w.clock["t"] += 1
    w.r.sync_platforms()
    assert w.bodies()[-2][1] == bonus_body(1800 - 60 + M) and not w.http.phone_locked()
    assert w.pv()["sequence"] is None
    w.r.equipment_add(w.eid, 15)                                   # +N in the same allowed range: at once
    w.r.sync_platforms()
    assert w.bodies()[-2][1] == bonus_body(45 * 60 - 60 + M)


def test_change_of_mind_during_the_wait_drops_the_sequence(w):
    seq(w)
    w.r.sync_platforms()                                           # lock, Wi-Fi cut at +120 s
    w.clock["t"] += 30
    w.r.equipment_add(w.eid, 15)                                   # allowed again before the cut
    assert cut_planned(w) is False
    w.clock["t"] += 100                                            # past the old deadline: no late cut
    assert cut_planned(w) is False
    w.r.equipment_cancel(w.eid)                                    # blocked again: a new wait, no cut yet
    assert cut_planned(w) is False
    w.man.read()
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1))
    w.clock["t"] += 119
    assert cut_planned(w) is False
    w.clock["t"] += 1
    assert cut_planned(w) is True


def test_wifi_cut_anyway_when_the_lock_fails(w):
    seq(w)
    w.http.post_status = 403
    w.r.sync_platforms()
    assert w.eq()["platform_state"] is None
    w.clock["t"] += 119
    assert cut_planned(w) is False
    w.clock["t"] += 1
    assert cut_planned(w) is True                                  # the network planning stays guaranteed
    assert "Phone : Wi-Fi coupé sans confirmation du verrouillage Family Link (délai écoulé)" in w.events()


@pytest.mark.parametrize("mode", ["off", "dry"])
def test_wifi_cut_after_the_delay_with_enforce_off_or_dry(w, mode):
    seq(w)
    w.r.enforcer.mode = mode
    w.r.sync_platforms()
    assert w.http.posts == []
    w.clock["t"] += 120
    assert cut_planned(w) is True


def test_known_state_at_start_waits_for_nothing(w):
    w.r.sync_platforms()                                           # blocked written (no delay)
    seq(w)                                                         # restart: phases forgotten
    assert cut_planned(w) is True                                  # already locked: cut at once


def test_other_equipment_are_not_delayed(w):
    seq(w)
    w.r.save_equipment(w.eid, {"name": "Phone", "platform": "none", "profile_id": w.pid, "macs": [PHONE_MAC]})
    assert cut_planned(w) is True and w.r.equipment_until(PHONE_MAC) == T0.replace(hour=18).timestamp()


# -- 0.23.6: no useless write, fresh card, restarts, deadlines -----------------------------------------
def test_planning_change_that_keeps_the_wanted_end_writes_nothing(w):
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()
    state, n = w.eq()["platform_state"], len(w.http.posts)
    assert state.startswith("bonus@")
    cut = w.store.save_profile(Profile(0, "Coupe", False, ()))
    w.r.set_equipment_profile(w.eid, cut)                          # the timer still decides: same end
    w.r.sync_platforms()
    assert len(w.http.posts) == n and w.eq()["platform_state"] == state
    free = w.store.save_profile(Profile(0, "Libre", True, ()))
    w.r.equipment_cancel(w.eid)                                    # back to the planning (closed)
    w.r.set_equipment_profile(w.eid, free)                         # planning open all day: the state changes
    w.r.sync_platforms()
    assert len(w.http.posts) > n and not w.http.phone_locked()


def test_planning_change_keeps_a_lock_in_place(w):
    w.r.sync_platforms()
    n = len(w.http.posts)
    w.r.set_equipment_profile(w.eid, w.store.save_profile(Profile(0, "Coupe", False, ())))
    w.r.sync_platforms()
    assert len(w.http.posts) == n and w.eq()["platform_state"] == "blocked"


def test_bonus_in_place_that_covers_the_range_is_not_rewritten(w):
    now = T0.timestamp()
    eq = {"platform_state": f"bonus@{int(now + 20 * 3600)}"}
    d = lambda until: rt.Decision(True, "planning", until, "x")
    want, held, _ = w.r._fl_want(d(now + 20 * 3600 + M - 1), eq, now)      # range ends under 24 h, bonus runs to it
    assert held and want == f"bonus@{int(now + 20 * 3600 + M - 1)}"
    assert not w.r._fl_want(d(now + 20 * 3600 + M + 60), eq, now)[1]       # bonus ends before the range: rewritten


def test_card_shows_the_new_state_right_after_a_write(w):
    assert w.pv()["read"] == "allowed"
    w.r.sync_platforms()                                           # lock, no tick
    assert w.pv()["read"] == "blocked"
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()
    assert w.pv()["read"] == "allowed" and w.pv()["bonus_until"]


def restart(w):
    """A new Runtime on the same base (what a restart gives), same settings as the fixture."""
    r = Runtime(Config.from_env(FLENV), w.store, FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo(), None, w.man)
    r.enforcer.mode = "on"
    r._fl_verify_s = (0, 0)
    r._fl_open_s, r._fl_block_s = w.r._fl_open_s, w.r._fl_block_s
    r._fl_mode = w.r._fl_mode
    return r


def test_cancelled_ids_and_unlisted_mode_survive_a_restart(w):
    w.http.hidden = {1}
    w.r.sync_platforms()                                           # lock not listed: accepted
    assert w.r._fl_unlisted == {w.eid: True}
    assert restart(w)._fl_unlisted == {w.eid: True}
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()                                           # bonus, our lock cancelled
    w.http.sticky.add(w.http.recs[-1][0])                          # Google keeps listing it once cancelled
    w.r.equipment_cancel(w.eid)
    w.r.sync_platforms()
    assert w.r._fl_dead and restart(w)._fl_dead == w.r._fl_dead


def test_a_restart_does_not_write_again_for_a_cancelled_id_still_listed(w):
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()
    w.http.sticky.add(w.http.recs[-1][0])
    w.r.equipment_cancel(w.eid)
    w.r.sync_platforms()                                           # bonus cancelled (still listed, running), lock
    n = len(w.http.posts)
    w.r = restart(w)
    w.tick(16)                                                     # the 15 min check, bonus still « running »
    w.r.sync_platforms()
    assert len(w.http.posts) == n


def test_planning_change_during_a_plus_n_then_lock_at_its_end(w):
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()
    n = len(w.http.posts)
    w.r.set_equipment_profile(w.eid, w.store.save_profile(Profile(0, "Coupe", False, ())))
    w.r.sync_platforms()
    assert len(w.http.posts) == n and not w.http.phone_locked()
    w.tick(31)                                                     # the +30 is over
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.http.phone_locked()


def test_shortened_range_writes_nothing_then_locks_at_its_end(w):
    w.at(18, 0)
    w.r.sync_platforms()
    n = len(w.http.posts)
    short = w.store.save_profile(Profile(0, "Court", False, tuple(Window(d, 18 * 60, 19 * 60) for d in range(7))))
    w.r.set_equipment_profile(w.eid, short)
    w.r.sync_platforms()
    assert len(w.http.posts) == n and not w.http.phone_locked()
    w.at(19, 0)
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.http.phone_locked()


def test_invalid_stored_state_is_ignored_and_stale_keys_purged(w):
    good = {"n": 1, "allowed": False, "since": 1.0, "confirmed": None, "done": False, "logged": False}
    w.store.set_settings({rt.FL_PHASE_KEY: json.dumps({str(w.eid): {**good, "n": None}, "9": {**good, "since": "x"},
                                                       "8": good, "x": good}),
                          rt.FL_UNLISTED_KEY: json.dumps({"8": True}), rt.FL_DEAD_KEY: json.dumps({"a": "b", "c": True})})
    r = restart(w)                                                 # no crash; nothing kept (8 is not a phone)
    assert r._fl_ph == {} and r._fl_unlisted == {} and r._fl_dead == {} and r._fl_ph_n == 0
    w.store.set_settings({rt.FL_PHASE_KEY: json.dumps({str(w.eid): good})})
    assert restart(w)._fl_ph == {w.eid: {**good, "relock": None}} and restart(w)._fl_ph_n == 1   # 0.23.6 field


def test_new_equipment_does_not_inherit_a_phase_of_a_reused_id(w):
    w.r.delete_equipment(w.eid)
    nid = w.eid                                                    # reused by the new equipment
    w.r._fl_ph[nid] = {"n": 5, "allowed": False, "since": 1.0, "confirmed": None, "done": False, "logged": False}
    w.r._fl_unlisted[nid] = True                                   # left by a thread that read the old one
    new = w.r.save_equipment(0, {"name": "Phone", "platform": "familylink", "profile_id": w.pid, "macs": [PHONE_MAC],
                                 "fl_child_id": KID, "fl_device_id": DEV})["id"]
    assert new == nid and new not in w.r._fl_unlisted
    assert w.r._fl_ph[new]["since"] != 1.0 and w.r._fl_ph[new]["n"] != 5      # a fresh phase


def test_sync_round_that_goes_past_the_deadline_pokes_the_enforcer(w):
    seq(w)
    w.r.sync_platforms()                                           # lock confirmed, Wi-Fi cut due at +120 s
    w.clock["t"] += 100
    pokes = []

    class Wake:
        def clear(self): pass
        def wait(self, t): w.r._stop.set()

    def slow_round():
        w.clock["t"] += 30                                         # a slow write: the deadline falls inside
    w.r._wake, w.r.enforcer.poke, w.r.sync_platforms = Wake(), lambda: pokes.append(1), slow_round
    w.r.run_sync()
    assert pokes == [1]


def test_sequence_wait_survives_a_restart(w):
    seq(w)
    w.r.sync_platforms()
    w.r.equipment_add(w.eid, 30)                                   # Wi-Fi open now, bonus in 60 s
    w.r.sync_platforms()
    n = len(w.http.posts)
    w.clock["t"] += 30
    w.r = restart(w)                                               # restart in the middle of the wait
    w.r.sync_platforms()
    assert len(w.http.posts) == n                                  # still waiting
    w.clock["t"] += 30                                             # 60 s after the start of the phase
    w.r.sync_platforms()
    assert len(w.http.posts) > n and not w.http.phone_locked()


def test_sync_thread_wakes_at_the_sequence_deadline(w):
    seq(w)
    pokes, waits = [], []

    class Wake:
        def clear(self): pass
        def set(self): pass

        def wait(self, t):
            waits.append(t)
            w.clock["t"] += t
            w.r._stop.set()
    w.r._wake, w.r.enforcer.poke = Wake(), lambda: pokes.append(1)
    w.r.run_sync()                                                 # lock written, Wi-Fi cut due in 120 s
    assert w.r._fl_deadline(w.clock["t"]) == T0.timestamp() + 120
    assert waits == [rt.SYNC_S]
    pokes.clear()                                                  # (the write itself poked the enforcer)
    w.clock["t"] = T0.timestamp() + 100
    w.r._stop.clear()
    w.r.run_sync()
    assert waits[-1] == pytest.approx(20.2) and pokes == [1]       # woken at the deadline, enforcer poked


# -- relock of a Wi-Fi-only phone (0.23.6, case of 2026-12-02) ----------------------------------
def locked_and_cut(w):
    """Blocked, lock confirmed, Wi-Fi cut: the steady state of a long « no Internet » planning."""
    seq(w)
    w.r.sync_platforms()
    w.clock["t"] += 120
    assert cut_planned(w) is True and w.http.phone_locked()


def test_lock_gone_at_google_opens_the_wifi_then_locks_then_cuts(w):
    locked_and_cut(w)
    w.http.recs.clear()                                            # our lock no longer listed (2026-12-02 08:00)
    w.tick(15)
    n = len(w.http.posts)
    w.r.sync_platforms()
    assert len(w.http.posts) == n                                  # nothing written while the phone is offline
    assert cut_planned(w) is False                                 # Wi-Fi opened again
    assert any("Wi-Fi rouvert pour reposer le verrouillage Family Link (verrouillage pc-home absent)" in e
               for e in w.events())
    t1 = w.clock["t"]
    assert w.pv()["sequence"] == {"kind": "relock", "at": t1 + 60}
    assert w.r._fl_deadline(t1) == t1 + 60                          # the sync thread wakes for the lock
    w.clock["t"] += 59
    w.man.read()
    w.r.sync_platforms()
    assert len(w.http.posts) == n                                  # the phone reconnects first
    w.clock["t"] += 1
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.http.phone_locked()
    assert any("ré-application Family Link (verrouillage pc-home absent) : verrouillé" in e for e in w.events())
    t2 = w.clock["t"]
    assert w.pv()["sequence"] == {"kind": "cut", "at": t2 + 120}
    w.clock["t"] += 119
    assert cut_planned(w) is False
    w.clock["t"] += 1
    assert cut_planned(w) is True                                  # cut again 120 s after the confirmation
    w.tick(15)
    n = len(w.http.posts)
    w.r.sync_platforms()                                           # lock listed: nothing more
    assert len(w.http.posts) == n and cut_planned(w) is True


def test_relock_that_is_not_confirmed_still_cuts_the_wifi(w):
    locked_and_cut(w)
    w.http.recs.clear()
    w.tick(15)
    w.r.sync_platforms()
    w.http.post_status = 403
    w.clock["t"] += 60
    w.r.sync_platforms()
    assert cut_planned(w) is False
    w.clock["t"] += 120
    assert cut_planned(w) is True                                  # the network planning stays guaranteed
    assert "Phone : Wi-Fi coupé sans confirmation du verrouillage Family Link (délai écoulé)" in w.events()


def test_relock_wait_survives_a_restart(w):
    locked_and_cut(w)
    w.http.recs.clear()
    w.tick(15)
    w.r.sync_platforms()
    n = len(w.http.posts)
    w.clock["t"] += 30
    w.r = restart(w)                                               # restart during the wait
    assert cut_planned(w) is False
    w.r.sync_platforms()
    assert len(w.http.posts) == n
    w.clock["t"] += 30
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.http.phone_locked()


def test_allowed_during_the_relock_wait_drops_it(w):
    locked_and_cut(w)
    w.http.recs.clear()
    w.tick(15)
    w.r.sync_platforms()
    w.r.equipment_add(w.eid, 30)                                   # « +30 » before the lock is written
    w.clock["t"] += 60
    w.r.sync_platforms()
    assert lock_body(1) not in [b for _, b in w.bodies()[-2:]]     # a bonus, no lock
    assert cut_planned(w) is False and not w.http.phone_locked()


def test_lock_cap_is_reset_on_a_new_day(w):
    locked_and_cut(w)
    w.r._fl_locks[w.eid] = rt.FL_LOCK_MAX                          # capped during the day (I2)
    w.http.recs.clear()
    w.tick(15)
    n = len(w.http.posts)
    w.r.sync_platforms()
    assert len(w.http.posts) == n and cut_planned(w) is True       # capped: nothing, Wi-Fi stays cut
    w.clock["t"] = T0.replace(day=29, hour=0, minute=1).timestamp()
    w.man.read()
    w.r.sync_platforms()
    assert cut_planned(w) is False                                 # new day: Wi-Fi opened, lock follows
    w.clock["t"] += 60
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.http.phone_locked()


def test_failed_relock_is_tried_again_with_the_wifi_open(w):
    locked_and_cut(w)
    w.http.recs.clear()
    w.tick(15)
    w.r.sync_platforms()                                           # Wi-Fi opened
    w.http.post_status = 403
    w.clock["t"] += 60
    w.r.sync_platforms()                                           # lock refused
    w.clock["t"] += 120
    assert cut_planned(w) is True                                  # cut without confirmation
    w.http.post_status = 200
    w.clock["t"] += rt.RETRY_STEPS_S[0]
    w.man.read()
    n = len(w.http.posts)
    w.r.sync_platforms()                                           # retry: Wi-Fi first, not a lock offline
    assert len(w.http.posts) == n and cut_planned(w) is False
    w.clock["t"] += 60
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.http.phone_locked()
    w.clock["t"] += 120
    assert cut_planned(w) is True


def test_wifi_reopening_is_capped_per_day(w):
    locked_and_cut(w)
    for i in range(rt.FL_REOPEN_MAX + 1):
        w.http.recs.append(w.http.rec(3, by=OTHER))                # unlock given from the app, again and again
        w.tick(15)
        n = len(w.http.posts)
        w.r.sync_platforms()
        if i < rt.FL_REOPEN_MAX:
            assert len(w.http.posts) == n and cut_planned(w) is False
            w.clock["t"] += 60
            w.r.sync_platforms()
            w.clock["t"] += 120
        else:                                                      # capped: written at once, Wi-Fi stays cut
            assert w.bodies()[-1] == (CREATE, lock_body(1)) and cut_planned(w) is True


# -- FL_WIFI=familylink: Family Link first, the box as a backstop (0.23.6) -----------------------
def fl_first(w):
    w.r._fl_open_s, w.r._fl_block_s = 60, 120
    w.r._fl_ph.clear()
    w.r._fl_mode = "familylink"


def test_default_mode_is_family_link_first():
    assert Config.from_env(FLENV).fl_wifi == "familylink"
    assert Config.from_env({**FLENV, "FL_WIFI": "planning"}).fl_wifi == "planning"
    assert Config.from_env({**FLENV, "FL_WIFI": "nonsense"}).fl_wifi == "familylink"


def test_blocked_phone_keeps_its_wifi_and_is_locked_at_once(w):
    fl_first(w)
    w.r.sync_platforms()
    assert w.bodies() == [(CREATE, lock_body(1))] and w.http.phone_locked()
    for _ in range(3):
        assert cut_planned(w) is False
        w.clock["t"] += 120
    st = next(e for e in w.r.equipment_status() if e["id"] == w.eid)
    assert st["wifi_always_open"] and st["platform_view"]["sequence"] is None
    assert st["platform_view"]["backstop"] is None
    assert "Wi-Fi jamais coupé, Family Link pilote le téléphone" in w.r.equipment_rule(PHONE_MAC)[1]
    assert w.r.equipment_until(PHONE_MAC) is None or w.r.equipment_until(PHONE_MAC) > w.clock["t"] + 3600


def test_allowed_phone_gets_its_bonus_at_once(w):
    fl_first(w)
    w.r.sync_platforms()
    w.r.equipment_add(w.eid, 30)
    w.r.sync_platforms()                                           # no 60 s wait: the phone is online
    assert w.bodies()[-2][1] == bonus_body(1800 + M) and not w.http.phone_locked()
    assert cut_planned(w) is False


def test_lock_gone_at_google_is_written_again_at_once(w):
    fl_first(w)
    w.r.sync_platforms()
    w.http.recs.clear()                                            # case of 2026-12-02 08:00
    w.tick(15)
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.http.phone_locked()
    assert cut_planned(w) is False
    assert not any("Wi-Fi rouvert" in e for e in w.events())


def test_box_backstop_when_the_session_expires_then_family_link_again(w):
    fl_first(w)
    w.r.sync_platforms()
    assert cut_planned(w) is False
    w.http.post_status = 401                                       # session ended by Google
    w.http.recs.clear()
    w.tick(15)
    w.r.sync_platforms()
    assert w.man.status()["state"] == "expired"
    assert cut_planned(w) is True                                  # the box cuts by the planning
    assert any("secours box : le Wi-Fi suit le planning (Family Link indisponible" in e for e in w.events())
    st = next(e for e in w.r.equipment_status() if e["id"] == w.eid)
    assert not st["wifi_always_open"] and st["platform_view"]["backstop"]
    w.man.status = lambda: {"state": "ok"}                         # not used by the rule: health comes from device()
    w.r.familylink_view = lambda eq: {"configured": True, "healthy": True}
    assert cut_planned(w) is False                                 # reliable again: Wi-Fi open
    assert "Phone : Family Link de nouveau fiable : Wi-Fi jamais coupé" in w.events()


def test_box_backstop_when_the_lock_stays_unconfirmed(w):
    fl_first(w)
    tries = []
    write = w.r._write_fl
    w.r._write_fl = lambda *a, **k: tries.append(1)                # the lock never lands (state stays unknown)
    w.r.sync_platforms()
    assert tries and cut_planned(w) is False                       # Family Link may still make it
    for _ in range(2):                                             # readings every 5 min, still healthy
        w.tick(5)
        assert cut_planned(w) is False
    w.clock["t"] += rt.FL_BACKSTOP_S - 10 * 60 - 1
    w.man.read()
    assert cut_planned(w) is False
    w.clock["t"] += 1
    assert cut_planned(w) is True                                  # 15 min unconfirmed: the box cuts
    assert any("verrouillage Family Link non confirmé depuis 15 min" in e for e in w.events())
    w.r._write_fl = write
    w.r._fail.clear()
    w.r.sync_platforms()                                           # Wi-Fi cut: Wi-Fi first (relock), then the lock
    w.clock["t"] += 60
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.http.phone_locked()
    assert cut_planned(w) is False                                 # confirmed: Family Link first again


def test_box_backstop_when_google_refuses(w):
    fl_first(w)
    w.http.post_status = 403                                       # refused: Family Link marked unavailable
    w.r.sync_platforms()
    assert cut_planned(w) is False                                 # backstop = the 0.23.2 sequence: 120 s for a lock
    w.clock["t"] += 120
    assert cut_planned(w) is True


def test_box_backstop_when_the_lock_is_missing_and_rewrites_are_used_up(w):
    fl_first(w)
    w.r.sync_platforms()
    assert cut_planned(w) is False                                 # the enforcer runs every round
    w.r._fl_locks[w.eid] = rt.FL_LOCK_MAX                          # 3 rewrites of the day used (I2)
    w.http.recs.clear()                                            # the lock is gone again
    w.tick(15)
    w.r.sync_platforms()
    assert cut_planned(w) is True                                  # nobody holds the phone: the box does
    assert any("verrouillage Family Link absent, réécritures du jour épuisées" in e for e in w.events())
    w.clock["t"] = T0.replace(day=29, hour=0, minute=1).timestamp()
    w.man.read()
    w.r.sync_platforms()                                           # new day: Wi-Fi first (relock), then the lock
    w.clock["t"] += 60
    w.r.sync_platforms()
    assert w.bodies()[-1] == (CREATE, lock_body(1)) and w.http.phone_locked()
    assert cut_planned(w) is False


def test_no_backstop_before_the_first_reading(w):
    fl_first(w)
    w.r.sync_platforms()
    w.man.state = "never"                                          # a start: nothing read yet
    w.man.last_ok_ts = 0
    assert cut_planned(w) is False
    assert not any("secours box" in e for e in w.events())
