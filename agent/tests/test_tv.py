"""TV as an equipment (0.21): follows its planning; « +N » opens it N more minutes (clock time),
then back to the planning. Same control as the consoles and the phones."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from pchome_agent import runtime as rt
from pchome_agent.api import Ctx, build_devices
from pchome_agent.config import Config
from pchome_agent.profiles import Profile, Window
from pchome_agent.runtime import Runtime
from pchome_agent.store.db import Store
from test_models_activity import hosts
from test_runtime import ENV, FakeClient, FakeEnforcer, FakeNintendo

TZ = ZoneInfo("Europe/Paris")
TV_PLAN = Profile(0, "TV", False, tuple(Window(d, 18 * 60, 20 * 60) for d in range(7)))
TV_MAC = "02:00:00:00:00:0b"


def at(h: int, m: int = 0, day: int = 23) -> float:
    return datetime(2026, 11, day, h, m, tzinfo=TZ).timestamp()


@pytest.fixture
def tv(monkeypatch):
    clock = {"t": at(12)}
    monkeypatch.setattr(rt.time, "time", lambda: clock["t"])
    store = Store(":memory:")
    store.record_hosts(1.0, hosts())
    r = Runtime(Config.from_env(ENV), store, FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo())
    r.apply_all()
    pid = store.save_profile(TV_PLAN)
    st = r.save_equipment(0, {"name": "TV", "platform": "none", "profile_id": pid, "macs": [TV_MAC.upper()]})
    return r, store, pid, st["id"], clock


def test_equipment_saved_with_its_planning(tv):
    r, store, pid, eid, _ = tv
    eq = store.equipment(eid)
    assert eq["macs"] == [TV_MAC] and eq["platform"] == "none" and eq["profile_id"] == pid
    st = next(e for e in r.public()["equipment"] if e["id"] == eid)
    assert st["profile_name"] == "TV" and st["timer_until"] is None and not st["allowed"]
    dev = next(d for d in build_devices(store, None, r.ctx) if d["mac"] == TV_MAC)
    assert dev["profile_name"] == "TV" and dev["desired_by"] == "equipment"   # the card shows its planning


def test_tv_follows_its_planning(tv):
    r, _, _, _, clock = tv
    allowed, reason = r.equipment_rule(TV_MAC)
    assert allowed is False and "planning TV" in reason
    assert r.equipment_until(TV_MAC) == at(18)                  # next opening of the planning
    clock["t"] = at(18, 30)
    assert r.equipment_rule(TV_MAC)[0] is True


def test_added_time_opens_internet_then_back_to_planning(tv):
    r, store, _, eid, clock = tv
    t0 = clock["t"]
    st = r.equipment_add(eid, 30)
    assert st["timer_until"] == t0 + 1800 and st["allowed"] and st["by"] == "timer"
    allowed, reason = r.equipment_rule(TV_MAC)
    assert allowed and "temps additionnel jusqu'à 12:30" in reason
    assert r.equipment_until(TV_MAC) == t0 + 1800
    r.equipment_add(eid, 60)                                    # adds to the time already running
    assert store.equipment(eid)["timer_until"] == t0 + 1800 + 3600
    clock["t"] += 1800 + 3600 + 1
    assert r.equipment_rule(TV_MAC)[0] is False                 # over: the planning again (closed at 13:30)
    assert store.equipment(eid)["timer_until"] is None
    assert [(g["console"], g["minutes"]) for g in store.grants_since(0)] == [(f"eq:{eid}", 60), (f"eq:{eid}", 30)]
    assert sum("fin du temps additionnel" in e["message"] for e in store.events()) == 1   # journaled once


def test_cancel_and_refusals(tv):
    r, store, _, eid, _ = tv
    for bad in (0, 7, 240, True, "30", None):
        with pytest.raises(ValueError):
            r.equipment_add(eid, bad)
    with pytest.raises(KeyError):
        r.equipment_add(999, 30)
    r.equipment_add(eid, 120)
    assert r.equipment_cancel(eid)["timer_until"] is None
    assert r.equipment_rule(TV_MAC)[0] is False
    assert any("temps additionnel annulé" in e["message"] for e in store.events())


def test_other_devices_are_not_affected(tv):
    r, _, _, eid, _ = tv
    r.equipment_add(eid, 30)
    assert r.equipment_rule("02:00:00:00:00:01") is None        # not an equipment: its own planning


def test_settings_refuse_bad_values(tv):
    r, _, pid, eid, _ = tv
    base = {"name": "Autre", "platform": "none", "profile_id": pid, "macs": ["02:00:00:00:00:0d"]}
    for bad in ({"profile_id": 9999}, {"macs": ["02:00:00:00:99:99"]}, {"macs": [TV_MAC]},
                {"name": "TV"}, {"name": ""}, {"platform": "familylink"}, {"platform": "xbox"},
                {"platform": "nintendo"}):                       # the Switch equipment already exists
        with pytest.raises(ValueError):
            r.save_equipment(0, {**base, **bad})
    r.enforcer.protected = frozenset({"02:00:00:00:00:0d"})
    with pytest.raises(ValueError):
        r.save_equipment(0, base)                               # protected device
    with pytest.raises(KeyError):
        r.save_equipment(999, {**base, "macs": []})


def test_delete_gives_the_devices_back_to_their_planning(tv):
    r, store, _, eid, _ = tv
    r.equipment_add(eid, 30)
    r.delete_equipment(eid)
    assert store.equipment(eid) is None
    assert r.equipment_rule(TV_MAC) is None
