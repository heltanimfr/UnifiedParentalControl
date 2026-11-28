"""PS4 parental control (Sony Family / psnfamily model): pure helpers, the mode machine,
and that the PS4 no longer uses the box Internet rule."""
from __future__ import annotations

import json
import types

import pytest

from pchome_agent.api import Ctx
from pchome_agent.config import Config
from pchome_agent.ps4 import (PS4Service, iso_to_min, same_limit, snapshot,
                              target_daily_min)
from pchome_agent.runtime import Runtime
from pchome_agent.store.db import Store

PS4_MAC = "02:00:00:00:00:b1"
ENV = {"BBOX_PASSWORD": "pw", "PS4_MAC": PS4_MAC}


# -- pure helpers -----------------------------------------------------------
@pytest.mark.parametrize("dur,mins", [
    ("P0D", 0), ("PT0S", 0), ("PT4H", 240), ("PT1H30M", 90),
    ("PT24H", 1440), ("P1D", 1440), ("PT45M", 45), (None, None), ("junk", None)])
def test_iso_to_min(dur, mins):
    assert iso_to_min(dur) == mins


def test_target_daily_min():
    assert target_daily_min("blocked", 240) == 0
    assert target_daily_min("unlocked", 240) == 240
    assert target_daily_min("extra", 240) == 240
    assert target_daily_min(None, 240) is None


def test_same_limit_quantised():
    assert same_limit(0, 0) and same_limit(240, 240)
    assert same_limit(240, 250)              # within Sony's 15-min quantum
    assert not same_limit(0, 240)
    assert same_limit(None, None) and not same_limit(None, 0)


def test_snapshot_reads_limit_usage_identity():
    pt = types.SimpleNamespace(
        limits=[types.SimpleNamespace(duration="PT4H")],
        usages=[types.SimpleNamespace(duration="PT1H")],
        on_limit_reached="FORCE_LOGOUT")
    child = types.SimpleNamespace(identity=types.SimpleNamespace(
        display_name="Child One", online_id="child_one", account_id="ACC"))
    snap = snapshot(pt, child)
    assert snap["limit_min"] == 240 and snap["used_min"] == 60
    assert snap["remaining_min"] == 180 and snap["on_limit"] == "FORCE_LOGOUT"
    assert snap["name"] == "Child One" and snap["online_id"] == "child_one"
    assert snapshot(None, None) is None


# -- service: mode machine (network stubbed) --------------------------------
class StubService(PS4Service):
    def __init__(self):
        self.store: dict = {}
        super().__init__("MID", "ACC", "Child One", "child_one",
                         mode_get=lambda: self.store.get("m"),
                         mode_set=lambda m: self.store.__setitem__("m", m))
        self.runs = 0

    def _run(self, fn):                       # never touch the network in tests
        self.runs += 1
        return True


def test_set_limit_blocked_then_unlocked():
    s = StubService()
    s.set_limit(0)
    assert s.store["m"]["mode"] == "blocked" and s.runs == 1
    assert s.command["status"] == "done"
    s.set_limit(None)
    assert s.store["m"]["mode"] == "unlocked" and s.runs == 2


def test_set_limit_rejects_direct_minutes():
    with pytest.raises(ValueError):
        StubService().set_limit(60)


def test_add_time_sets_bonus_on_top_of_block():
    s = StubService()
    s.set_limit(0)                            # blocked baseline
    s.add_time(30)
    m = s.store["m"]
    assert m["mode"] == "extra" and m["bonus_min"] == 30
    with pytest.raises(ValueError):
        s.add_time(0)


def test_status_shape():
    s = StubService()
    s.set_limit(0)
    st = s.status()
    assert st["configured"] and st["mode"] == "blocked"
    assert st["choices"] == [0, None] and 30 in st["extra_choices"]


# -- runtime: the PS4 no longer cuts Internet, and no secret leaks ----------
class FakePS4:
    def __init__(self):
        self.tokens_get = self.tokens_set = self.member_get = self.member_set = None
        self.mode_get = self.mode_set = self.on_event = None

    def apply(self):
        pass

    def shutdown(self):
        pass

    @property
    def configured(self):
        return bool(self.tokens_get and self.tokens_get()
                    and self.member_get and self.member_get())

    def status(self):
        return {"configured": self.configured}


class _FakeClient:
    def reconfigure(self, *a):
        pass


class _FakeEnf:
    mode, protected = "off", frozenset()


@pytest.fixture
def env():
    store = Store(":memory:")
    r = Runtime(Config.from_env(ENV), store, _FakeClient(), Ctx(), _FakeEnf(), None, FakePS4())
    r.apply_all()
    return r


def test_ps4_is_not_in_the_internet_rule(env):
    env.save_ps4_mode({"mode": "blocked"})
    assert env.console_rule(PS4_MAC) is None          # control is Sony-side, Internet untouched
    assert env.console_until(PS4_MAC) is None


def test_ps4_connected_member_in_public_without_secret(env):
    env.save_ps4_tokens({"access_token": "AAsecretAA", "refresh_token": "RRsecretRR",
                         "access_expires_at": 0, "refresh_expires_at": 0})
    env.save_ps4_member({"member_id": "MID", "account_id": "ACC",
                         "name": "Child One", "online_id": "child_one"})
    pub = env.public()
    assert pub["ps4"]["connected"] is True
    assert pub["ps4"]["member"]["name"] == "Child One"
    assert pub["ps4"]["macs"] == [PS4_MAC]
    blob = json.dumps(pub)
    assert "AAsecretAA" not in blob and "RRsecretRR" not in blob   # token is a secret


def test_ps4_logout_clears_tokens_and_member(env):
    env.save_ps4_tokens({"access_token": "x", "refresh_token": "y",
                         "access_expires_at": 0, "refresh_expires_at": 0})
    env.save_ps4_member({"member_id": "MID", "name": "Child One"})
    env.ps4_logout()
    assert env.ps4_tokens() is None and env.ps4_member() is None


def test_end_extra_back_to_block_or_unlock():
    s = StubService()
    with pytest.raises(ValueError):
        s.end_extra()                         # no « +N » running
    s.set_limit(0)
    s.add_time(30)
    assert s.status()["extra_active"]
    s.end_extra()
    assert s.store["m"]["mode"] == "blocked" and not s.status()["extra_active"]
    s.set_limit(None)
    s.add_time(60)                            # bonus on top of « débloquée »
    assert s.store["m"]["mode"] == "unlocked" and s.status()["extra_active"]
    s.end_extra()
    assert s.store["m"]["mode"] == "unlocked" and "bonus_min" not in s.store["m"]
    assert not s.status()["extra_active"]


def test_bonus_of_another_day_is_not_active():
    s = StubService()
    s.set_limit(0)
    s.add_time(30)
    s.store["m"]["day"] = "2000-01-01"
    assert not s.status()["extra_active"]
    with pytest.raises(ValueError):
        s.end_extra()
