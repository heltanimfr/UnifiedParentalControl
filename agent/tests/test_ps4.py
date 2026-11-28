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


# -- service: allowed / blocked (network stubbed) -----------------------------
class FakeOhana:
    def __init__(self):
        self.calls = []

    async def set_on_limit_action(self, mid, action):
        self.calls.append(("on_limit", action))

    async def set_daily_limit(self, mid, seconds):
        self.calls.append(("daily", seconds))

    async def set_today_limit(self, member, seconds):
        self.calls.append(("today", seconds))


class StubService(PS4Service):
    def __init__(self):
        super().__init__("MID", "ACC", "Child One", "child_one", unlock_min=240)
        self.client = FakeOhana()
        self.runs = 0

    def _run(self, fn):                       # never touch the network in tests
        import asyncio
        self.runs += 1
        return asyncio.run(fn(self.client, types.SimpleNamespace(member_id="MID")))


def test_set_allowed_blocks_or_unlocks():
    s = StubService()
    s.set_allowed(False)
    assert s.client.calls == [("on_limit", "FORCE_LOGOUT"), ("daily", 0), ("today", 0)]
    assert s.command["status"] == "done" and s.command["label"] == "Bloquer"
    s.client.calls.clear()
    s.set_allowed(True)
    assert s.client.calls == [("on_limit", "FORCE_LOGOUT"), ("daily", 240 * 60), ("today", 0)]
    assert s.runs == 2


def test_set_limit_rejects_direct_minutes():
    with pytest.raises(ValueError):
        StubService().set_limit(60)


def test_status_shape():
    s = StubService()
    s.set_allowed(False)
    st = s.status()
    assert st["configured"] and st["unlock_min"] == 240
    assert "mode" not in st and "extra_choices" not in st          # no more modes (0.21)
    s._state = {"name": "Child One", "limit_min": 240, "used_min": 60, "remaining_min": 180}
    s.last_ok_ts = 1000.0
    assert s.status()["playable_until"] == 1000.0 + 180 * 60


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


def test_ps4_wifi_never_cut(env):
    """Exception kept: the PS4 stays online (Sony's block needs it), whatever its planning."""
    eq = env.store.equipments()[0]
    assert eq["platform"] == "ps4" and eq["macs"] == [PS4_MAC]            # PS4_MAC migrated
    assert eq["profile_id"] == env.store.closed_id()                     # never chosen: « Pas d'internet »
    allowed, reason = env.equipment_rule(PS4_MAC)
    assert allowed is True and "PS4" in reason
    assert env.equipment_until(PS4_MAC) is None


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
