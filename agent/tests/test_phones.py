"""Children's phones: each follows its own planning; « +N » opens Internet on that phone only, then back."""
from __future__ import annotations

import pytest

from pchome_agent import runtime as rt
from pchome_agent.api import Ctx
from pchome_agent.config import Config
from pchome_agent.runtime import Runtime
from pchome_agent.store.db import Store
from test_models_activity import hosts
from test_runtime import ENV, FakeClient, FakeEnforcer, FakeNintendo


@pytest.fixture
def ph(monkeypatch):
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(rt.time, "time", lambda: clock["t"])
    store = Store(":memory:")
    hs = hosts()
    store.record_hosts(1.0, hs)
    r = Runtime(Config.from_env(ENV), store, FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo())
    r.apply_all()
    free = [h.mac for h in hs if h.mac not in r.enforcer.protected and h.mac not in r.nintendo_macs]
    return r, store, free[0], free[1], clock


def test_settings_link_phones(ph):
    r, _, a, b, _ = ph
    r.update_phones([a.upper(), b])
    assert r.phone_macs == {a, b}
    st = r.phone_status()
    assert st["configured"] and st["until"] == {} and st["extra_choices"] == [30, 60, 120]
    assert r.public()["phones"]["macs"] == sorted([a, b])


def test_settings_refuse_bad_values(ph):
    r, _, a, b, _ = ph
    with pytest.raises(ValueError):
        r.update_phones(["02:00:00:00:99:99"])            # unknown device
    r.update_tv([b], None)
    with pytest.raises(ValueError):
        r.update_phones([b])                              # already the TV
    r.enforcer.protected = frozenset({a})
    with pytest.raises(ValueError):
        r.update_phones([a])                              # protected device


def test_each_phone_has_its_own_timer(ph):
    r, store, a, b, clock = ph
    r.update_phones([a, b])
    assert r.console_rule(a) is None                      # None = its planning applies
    st = r.phone_add(a, 30)
    assert st["until"] == {a: clock["t"] + 1800}
    allowed, reason = r.console_rule(a)
    assert allowed and "téléphone" in reason
    assert r.console_until(a) == clock["t"] + 1800
    assert r.console_rule(b) is None                      # the other phone is untouched
    r.phone_add(a, 60)                                    # adds to the time already running
    assert r.phone_status()["until"][a] == clock["t"] + 1800 + 3600
    clock["t"] += 1800 + 3600 + 1
    assert r.console_rule(a) is None                      # over: planning again
    assert r.phone_status()["until"] == {}
    assert [g["minutes"] for g in store.grants_since(0)] == [60, 30]
    assert any("fin du temps ajouté" in e["message"] for e in store.events())


def test_cancel_and_refusals(ph):
    r, _, a, b, _ = ph
    with pytest.raises(ValueError):
        r.phone_add(a, 30)                                # not declared as a phone yet
    r.update_phones([a])
    for bad in (15, 0, True, "30", None, 180):
        with pytest.raises(ValueError):
            r.phone_add(a, bad)
    r.phone_add(a, 120)
    assert r.phone_cancel(a)["until"] == {}
    assert r.console_rule(a) is None
    with pytest.raises(ValueError):
        r.phone_cancel(b)


def test_removed_phone_loses_its_added_time(ph):
    r, _, a, b, _ = ph
    r.update_phones([a, b])
    r.phone_add(a, 30)
    r.update_phones([b])
    assert r.phone_status()["until"] == {}
    assert r.console_rule(a) is None


def test_api_routes(tmp_path):
    import json
    import threading
    import urllib.error
    import urllib.request
    from types import SimpleNamespace

    from pchome_agent.api import make_handler, serve

    store = Store(str(tmp_path / "p.sqlite"))
    hs = hosts()
    store.record_hosts(1.0, hs)
    r = Runtime(Config.from_env(ENV), store, FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo())
    r.apply_all()
    mac = next(h.mac for h in hs if h.mac not in r.enforcer.protected and h.mac not in r.nintendo_macs)
    col = SimpleNamespace(last_ok_ts=None, last_error=None, client=SimpleNamespace(last_latency_s=None))
    httpd = serve("127.0.0.1", 0, make_handler(store, col, "tok", 10, runtime=r))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"

    def call(method, path, body=None):
        req = urllib.request.Request(base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer tok"})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    try:
        assert call("PUT", f"/api/phones/{mac}/extra", {"minutes": 30})[0] == 400   # not a phone yet
        assert call("PUT", "/api/settings/phones", {"macs": [mac]})[0] == 200
        code, st = call("PUT", f"/api/phones/{mac}/extra", {"minutes": 60})
        assert code == 200 and mac in st["until"]
        assert call("GET", "/api/phones")[1]["until"][mac] == st["until"][mac]
        dev = next(d for d in call("GET", "/api/devices")[1]["devices"] if d["mac"] == mac)
        assert dev["console"] == "phone"
        code, st = call("PUT", f"/api/phones/{mac}/cancel", {})
        assert code == 200 and st["until"] == {}
        assert call("GET", "/api/settings")[1]["phones"]["macs"] == [mac]
    finally:
        httpd.shutdown()
