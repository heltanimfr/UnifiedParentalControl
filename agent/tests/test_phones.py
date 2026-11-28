"""Children's phones as equipment (0.21): each its own planning and timer; one phone may have
several MACs (random MAC + MLO MAC), all following the same rule; the page's API routes."""
from __future__ import annotations

import pytest

from pchome_agent import runtime as rt
from pchome_agent.api import Ctx
from pchome_agent.config import Config
from pchome_agent.runtime import Runtime
from pchome_agent.store.db import Store
from test_models_activity import hosts
from test_runtime import ENV, FakeClient, FakeEnforcer, FakeNintendo

A1, A2, B = "02:00:00:00:00:0d", "02:00:00:00:00:0e", "02:00:00:00:00:12"


@pytest.fixture
def ph(monkeypatch):
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(rt.time, "time", lambda: clock["t"])
    store = Store(":memory:")
    store.record_hosts(1.0, hosts())
    r = Runtime(Config.from_env(ENV), store, FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo())
    r.apply_all()
    a = r.save_equipment(0, {"name": "Téléphone A", "macs": [A1, A2]})["id"]       # two MACs
    b = r.save_equipment(0, {"name": "Téléphone B", "macs": [B]})["id"]
    return r, store, a, b, clock


def test_no_planning_means_no_internet(ph):
    r, store, a, _, _ = ph
    eq = store.equipment(a)
    assert eq["profile_id"] == store.closed_id() and eq["platform"] == "none"
    assert r.equipment_rule(A1)[0] is False and r.equipment_rule(A2)[0] is False


def test_all_macs_of_a_phone_follow_the_same_rule(ph):
    """Case of 2026-11-28: the second MAC of a phone stayed cut. Both now follow the equipment."""
    r, _, a, _, clock = ph
    r.equipment_add(a, 30)
    assert r.equipment_rule(A1)[0] is True and r.equipment_rule(A2)[0] is True
    assert r.equipment_until(A1) == r.equipment_until(A2) == clock["t"] + 1800


def test_each_phone_has_its_own_timer(ph):
    r, store, a, b, clock = ph
    r.equipment_add(a, 60)
    assert r.equipment_rule(B)[0] is False                      # the other phone is untouched
    r.equipment_add(b, 15)
    clock["t"] += 15 * 60 + 1
    assert r.equipment_rule(B)[0] is False and r.equipment_rule(A1)[0] is True
    clock["t"] += 3600
    assert r.equipment_rule(A1)[0] is False


def test_planning_change_from_the_device_card(ph):
    r, store, a, _, _ = ph
    st = r.set_equipment_profile(a, store.parents_id())
    assert st["profile_name"] == "Pas de restriction" and st["allowed"]
    with pytest.raises(ValueError):
        r.set_equipment_profile(a, 9999)


def test_a_mac_belongs_to_one_equipment(ph):
    r, _, _, b, _ = ph
    with pytest.raises(ValueError, match="autre équipement"):
        r.save_equipment(b, {"name": "Téléphone B", "macs": [B, A1]})


def test_api_routes(tmp_path):
    import json
    import threading
    import urllib.error
    import urllib.request
    from types import SimpleNamespace

    from pchome_agent.api import make_handler, serve

    store = Store(str(tmp_path / "p.sqlite"))
    store.record_hosts(1.0, hosts())
    r = Runtime(Config.from_env(ENV), store, FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo())
    r.apply_all()
    col = SimpleNamespace(last_ok_ts=None, last_error=None, client=SimpleNamespace(last_latency_s=None))
    httpd = serve("127.0.0.1", 0, make_handler(store, col, "tok", 10, ctx=r.ctx, runtime=r))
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
        assert call("POST", "/api/equipment", {"name": "Tel", "macs": ["02:00:00:00:99:99"]})[0] == 400
        code, eq = call("POST", "/api/equipment", {"name": "Tel", "macs": [A1, A2]})
        assert code == 201 and eq["macs"] == [A1, A2]
        eid = eq["id"]
        assert call("PUT", f"/api/equipment/{eid}/extra", {"minutes": 7})[0] == 400
        code, st = call("PUT", f"/api/equipment/{eid}/extra", {"minutes": 60})
        assert code == 200 and st["timer_until"] and st["allowed"]
        view = call("GET", "/api/equipment")[1]
        assert view["extra_choices"] == [15, 30, 60, 120, 180]
        assert next(e for e in view["equipment"] if e["id"] == eid)["timer_until"] == st["timer_until"]
        dev = next(d for d in call("GET", "/api/devices")[1]["devices"] if d["mac"] == A2)
        assert dev["equipment"] == eid and dev["desired"] == "free" and dev["desired_by"] == "equipment"
        code, st = call("PUT", f"/api/equipment/{eid}/cancel", {})
        assert code == 200 and st["timer_until"] is None
        code, res = call("PUT", f"/api/devices/{A1}/profile", {"profile_id": store.parents_id()})
        assert code == 200 and res["equipment"] == eid and store.equipment(eid)["profile_id"] == store.parents_id()
        code, st = call("PUT", f"/api/equipment/{eid}", {"name": "Tel 2", "macs": [A1], "profile_id": None})
        assert code == 200 and st["name"] == "Tel 2" and st["macs"] == [A1]
        assert any(e["id"] == eid for e in call("GET", "/api/settings")[1]["equipment"])
        assert call("PUT", "/api/equipment/999/extra", {"minutes": 30})[0] == 404
        assert call("PUT", "/api/equipment/0", {"name": "Neuf", "macs": []})[0] == 404     # creation = POST only
        assert call("DELETE", f"/api/equipment/{eid}")[0] == 200
        assert call("DELETE", f"/api/equipment/{eid}")[0] == 404
        for gone in ("/api/tv/extra", f"/api/phones/{A1}/extra", "/api/nintendo/extra", "/api/ps4/limit"):
            assert call("PUT", gone, {"minutes": 30})[0] == 404       # 0.20 routes removed
    finally:
        httpd.shutdown()
