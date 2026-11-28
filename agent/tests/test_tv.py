"""TV: follows its planning; « +N » opens Internet N more minutes, then back to the planning."""
from __future__ import annotations

import pytest

from pchome_agent import runtime as rt
from pchome_agent.api import Ctx
from pchome_agent.config import Config
from pchome_agent.profiles import Profile, Window
from pchome_agent.runtime import Runtime
from pchome_agent.store.db import Store
from test_models_activity import hosts
from test_runtime import ENV, FakeClient, FakeEnforcer, FakeNintendo

TV_PLAN = Profile(0, "TV", False, (Window(0, 18 * 60, 20 * 60),))


@pytest.fixture
def tv(monkeypatch):
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(rt.time, "time", lambda: clock["t"])
    store = Store(":memory:")
    hs = hosts()
    store.record_hosts(1.0, hs)
    r = Runtime(Config.from_env(ENV), store, FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo())
    r.apply_all()
    mac = next(h.mac for h in hs if h.mac not in r.enforcer.protected)
    pid = store.save_profile(TV_PLAN)
    return r, store, mac, pid, clock


def test_settings_link_the_tv_and_assign_its_planning(tv):
    r, store, mac, pid, _ = tv
    r.update_tv([mac.upper()], pid)
    assert r.tv_macs == {mac}
    assert store.assignments()[mac] == pid                  # the TV planning is applied to the device
    st = r.tv_status()
    assert st["configured"] and st["profile_name"] == "TV" and st["until"] is None
    assert r.public()["tv"]["macs"] == [mac]


def test_settings_refuse_bad_values(tv):
    r, _, mac, pid, _ = tv
    with pytest.raises(ValueError):
        r.update_tv([mac], 9999)                            # unknown planning
    with pytest.raises(ValueError):
        r.update_tv(["02:00:00:00:99:99"], pid)             # unknown device
    r.enforcer.protected = frozenset({mac})
    with pytest.raises(ValueError):
        r.update_tv([mac], pid)                             # protected device


def test_tv_follows_its_planning_without_added_time(tv):
    r, _, mac, pid, _ = tv
    r.update_tv([mac], pid)
    assert r.console_rule(mac) is None                      # None = the profile applies
    assert r.console_until(mac) is None


def test_added_time_opens_internet_then_back_to_planning(tv):
    r, store, mac, pid, clock = tv
    r.update_tv([mac], pid)
    st = r.tv_add(30)
    assert st["until"] == clock["t"] + 1800
    allowed, reason = r.console_rule(mac)
    assert allowed and "TV : temps ajouté" in reason
    assert r.console_until(mac) == clock["t"] + 1800
    r.tv_add(60)                                            # adds to the time already running
    assert r.tv_status()["until"] == clock["t"] + 1800 + 3600
    clock["t"] += 1800 + 3600 + 1
    assert r.console_rule(mac) is None                      # over: planning again
    assert r.tv_status()["until"] is None
    assert [g["minutes"] for g in store.grants_since(0)] == [60, 30]
    assert any("fin du temps ajouté" in e["message"] for e in store.events())


def test_cancel_and_refusals(tv):
    r, _, mac, pid, _ = tv
    with pytest.raises(ValueError):
        r.tv_add(30)                                        # no TV device chosen yet
    r.update_tv([mac], pid)
    for bad in (15, 0, True, "30", None):
        with pytest.raises(ValueError):
            r.tv_add(bad)
    r.tv_add(120)
    assert r.tv_cancel()["until"] is None
    assert r.console_rule(mac) is None


def test_other_devices_are_not_affected(tv):
    r, _, mac, pid, _ = tv
    r.update_tv([mac], pid)
    r.tv_add(30)
    other = next(h.mac for h in hosts() if h.mac != mac and h.mac not in r.enforcer.protected)
    assert r.console_rule(other) is None
