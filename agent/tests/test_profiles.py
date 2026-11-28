"""Profiles: rules (pure), storage, protected devices, HTTP API."""
import json
import threading
import urllib.error
import urllib.request
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from pchome_agent.api import Ctx, build_devices, build_profiles, make_handler, serve
from pchome_agent.profiles import Profile, Window, is_allowed, next_change, parse_hhmm
from pchome_agent.store.db import Store
from test_models_activity import hosts

TZ = ZoneInfo("Europe/Paris")
# Exemple de l'utilisateur : samedi 15-16, dimanche 16-18
ENFANT = Profile(id=0, name="Enfant", always_free=False,
                 windows=(Window(5, 15 * 60, 16 * 60), Window(6, 16 * 60, 18 * 60)))


def at(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=TZ)


# 2026-11-14 is a Saturday, 2026-11-15 a Sunday, 2026-11-16 a Monday
def test_user_example_saturday_and_sunday():
    assert at(2026, 11, 14, 14, 59).weekday() == 5
    assert not is_allowed(ENFANT, at(2026, 11, 14, 14, 59))
    assert is_allowed(ENFANT, at(2026, 11, 14, 15, 0))
    assert is_allowed(ENFANT, at(2026, 11, 14, 15, 59))
    assert not is_allowed(ENFANT, at(2026, 11, 14, 16, 0))      # end is exclusive
    assert is_allowed(ENFANT, at(2026, 11, 15, 17, 30))
    assert not is_allowed(ENFANT, at(2026, 11, 16, 17, 30))     # Monday: nothing allowed
    assert ENFANT.minutes_per_week() == 180


def test_next_change():
    assert next_change(ENFANT, at(2026, 11, 13, 23, 0)) == at(2026, 11, 14, 15, 0)
    assert next_change(ENFANT, at(2026, 11, 14, 15, 30)) == at(2026, 11, 14, 16, 0)
    assert next_change(ENFANT, at(2026, 11, 15, 18, 0)) == at(2026, 11, 21, 15, 0)
    free = Profile(1, "Pas de restriction", True)
    assert is_allowed(free, at(2026, 11, 16, 3, 0)) and next_change(free, at(2026, 11, 16, 3, 0)) is None
    never = Profile(2, "Coupé", False)
    assert not is_allowed(never, at(2026, 11, 16, 3, 0)) and next_change(never, at(2026, 11, 16, 3, 0)) is None


def test_adjacent_windows_do_not_flip():
    p = Profile(0, "Soir", False, (Window(0, 18 * 60, 20 * 60), Window(0, 20 * 60, 21 * 60)))
    assert next_change(p, at(2026, 11, 16, 18, 30)) == at(2026, 11, 16, 21, 0)


@pytest.mark.parametrize("bad", [
    Profile(0, "", False),
    Profile(0, "x" * 31, False),
    Profile(0, "A", False, (Window(7, 0, 60),)),
    Profile(0, "A", False, (Window(0, 600, 600),)),
    Profile(0, "A", False, (Window(0, 0, 1441),)),
    Profile(0, "A", False, (Window(0, 600, 700), Window(0, 650, 800))),
])
def test_invalid_profiles(bad):
    with pytest.raises(ValueError):
        bad.validate()


def test_parse_hhmm():
    assert parse_hhmm("15:30") == 930 and parse_hhmm("24:00") == 1440
    for s in ("25:00", "10:60", "abc"):
        with pytest.raises(ValueError):
            parse_hhmm(s)


def _store():
    st = Store(":memory:")
    st.record_hosts(1000.0, hosts())
    return st


def test_store_fixed_profiles_and_guards():
    st = _store()
    opened, closed = st.profiles()
    assert (opened.name, opened.system, opened.always_free) == ("Pas de restriction", 1, True)
    assert (closed.name, closed.system, closed.always_free, closed.windows) == ("Pas d'internet", 2, False, ())
    pid = st.save_profile(ENFANT)
    with pytest.raises(ValueError):
        st.save_profile(Profile(0, "Enfant", True))                 # duplicate name
    for fixed in (opened, closed):
        with pytest.raises(ValueError):
            st.save_profile(Profile(fixed.id, fixed.name, not fixed.always_free))
        with pytest.raises(ValueError):
            st.delete_profile(fixed.id)
    mac = hosts()[0].mac
    st.assign(mac, pid)
    assert st.assignments() == {mac: pid}
    st.delete_profile(pid)                                          # device falls back to « Pas d'internet »
    assert st.assignments() == {}
    with pytest.raises(KeyError):
        st.assign("02:ff:ff:ff:ff:ff", opened.id)


def test_old_database_is_migrated(tmp_path):
    import sqlite3
    db = tmp_path / "old.sqlite"
    Store(str(db))
    con = sqlite3.connect(db)
    con.execute("UPDATE profiles SET name = 'Parents' WHERE system = 1")
    con.execute("DELETE FROM profiles WHERE system = 2")
    con.execute("INSERT INTO profiles(name, always_free, system) VALUES ('Pas d''internet', 1, 0)")
    con.commit(); con.close()
    names = {(p.name, p.system) for p in Store(str(db)).profiles()}
    assert ("Pas de restriction", 1) in names and ("Pas d'internet", 2) in names
    assert ("Pas d'internet (ancien)", 0) in names


def test_devices_get_desired_state_and_protected_stay_parents():
    st = _store()
    pid = st.save_profile(ENFANT)
    hs = hosts()
    kid, prot = hs[0].mac, hs[1].mac
    st.assign(kid, pid)
    st.assign(prot, pid)                                            # must be ignored: protected
    clock = lambda: at(2026, 11, 14, 15, 30).timestamp()
    ctx = Ctx(frozenset({prot}), "Europe/Paris", clock)
    devs = {d["mac"]: d for d in build_devices(st, None, ctx)}
    assert devs[kid]["profile_name"] == "Enfant" and devs[kid]["desired"] == "free"
    assert devs[kid]["desired_until"].startswith("2026-11-14T16:00")
    assert devs[prot]["protected"] and devs[prot]["profile_name"] == "Pas de restriction" and devs[prot]["desired"] == "free"
    other = devs[hs[2].mac]
    assert other["profile_name"] == "Pas d'internet" and other["profile_default"] and other["desired"] == "blocked"
    ctx2 = Ctx(frozenset({prot}), "Europe/Paris", lambda: at(2026, 11, 16, 10, 0).timestamp())
    assert {d["mac"]: d for d in build_devices(st, None, ctx2)}[kid]["desired"] == "blocked"
    counts = {p["name"]: p["devices"] for p in build_profiles(st, ctx)}
    assert counts == {"Pas de restriction": 1, "Enfant": 1, "Pas d'internet": len(hs) - 2}


# -- HTTP ----------------------------------------------------------------------
@pytest.fixture
def api():
    st = _store()
    prot = hosts()[1].mac
    col = SimpleNamespace(last_ok_ts=None, last_error=None, client=SimpleNamespace(last_latency_s=None))
    httpd = serve("127.0.0.1", 0, make_handler(st, col, "tok", 10, Ctx(frozenset({prot}))))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield st, f"http://127.0.0.1:{httpd.server_port}", prot
    httpd.shutdown()


def call(method, url, body=None, token="tok"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_api_profile_lifecycle(api):
    st, base, prot = api
    body = {"name": "Enfant 1", "always_free": False,
            "windows": [{"day": 5, "start": "15:00", "end": "16:00"}, {"day": 6, "start": "16:00", "end": "18:00"}]}
    code, p = call("POST", f"{base}/api/profiles", body)
    assert code == 201 and p["minutes_per_week"] == 180
    pid = p["id"]
    body["windows"].append({"day": 2, "start": "14:00", "end": "16:00"})
    code, p = call("PUT", f"{base}/api/profiles/{pid}", body)
    assert code == 200 and p["minutes_per_week"] == 300
    assert call("POST", f"{base}/api/profiles", {"name": "X", "windows": [{"day": 1, "start": "18:00", "end": "17:00"}]})[0] == 400
    assert call("POST", f"{base}/api/profiles", body)[0] == 400                      # duplicate name
    mac = hosts()[0].mac
    assert call("PUT", f"{base}/api/devices/{mac}/profile", {"profile_id": pid}) == (200, {"mac": mac, "profile_id": pid})
    assert call("PUT", f"{base}/api/devices/{prot}/profile", {"profile_id": pid})[0] == 409
    assert call("PUT", f"{base}/api/devices/{mac}/profile", {"profile_id": 999})[0] == 404
    assert call("PUT", f"{base}/api/devices/{mac}/profile", {"profile_id": "1"})[0] == 400
    code, lst = call("GET", f"{base}/api/profiles")
    counts = {p["name"]: p["devices"] for p in lst["profiles"]}
    assert counts["Pas de restriction"] == 1 and counts["Enfant 1"] == 1 and counts["Pas d'internet"] == 26
    for fixed in (p for p in lst["profiles"] if p["system"]):
        assert call("DELETE", f"{base}/api/profiles/{fixed['id']}")[0] == 409
        assert call("PUT", f"{base}/api/profiles/{fixed['id']}", {"name": fixed["name"], "always_free": not fixed["always_free"]})[0] == 400
    assert call("DELETE", f"{base}/api/profiles/{pid}") == (200, {"deleted": pid})
    assert call("GET", f"{base}/api/profiles", token="bad")[0] == 401
    code, health = call("GET", f"{base}/api/health")
    assert health["box_writes"] is False
