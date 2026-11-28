"""Nintendo console control, with a fake console (no call to Nintendo)."""
from __future__ import annotations

import asyncio
import enum
import sys
import types

import pytest

from pchome_agent.config import Config
from pchome_agent.nintendo import NintendoError, NintendoService, snapshot


class _RestrictionMode(enum.IntEnum):
    FORCED_TERMINATION = 0
    ALARM = 1


@pytest.fixture(autouse=True)
def fake_library(monkeypatch):
    """Only RestrictionMode is imported from the library when applying a limit."""
    pkg = types.ModuleType("pynintendoparental")
    mod = types.ModuleType("pynintendoparental.enum")
    mod.RestrictionMode = _RestrictionMode
    monkeypatch.setitem(sys.modules, "pynintendoparental", pkg)
    monkeypatch.setitem(sys.modules, "pynintendoparental.enum", mod)


class FakeConsole:
    def __init__(self, limit=60, extra=None, forced=False, played=20):
        self.device_id, self.name, self.model = "dev1", "Switch salon", "Switch"
        self.limit_time, self.extra_playing_time, self.forced_termination_mode = limit, extra, forced
        self.today_playing_time = played
        self.today_time_remaining = max(0, (limit or 0) - played)
        self.last_sync = 1.0
        self.calls: list = []

    async def cancel_extra_time(self):
        self.calls.append("cancel_extra")
        self.extra_playing_time = None

    async def set_restriction_mode(self, mode):
        self.calls.append(("mode", mode))
        self.forced_termination_mode = mode == _RestrictionMode.FORCED_TERMINATION

    async def add_extra_time(self, minutes):
        self.calls.append(("extra", minutes))
        self.extra_playing_time = (self.extra_playing_time or 0) + minutes
        self.today_time_remaining = max(0, self.limit_time + self.extra_playing_time - self.today_playing_time)

    async def update_max_daily_playtime(self, minutes):
        if self.extra_playing_time:
            raise RuntimeError("extra playing time active")
        self.calls.append(("limit", minutes))
        self.limit_time = minutes
        self.today_time_remaining = 0 if minutes < 0 else max(0, minutes - self.today_playing_time)


class FakeParental:
    def __init__(self, *consoles):
        self.devices = {c.device_id + str(i): c for i, c in enumerate(consoles)}

    async def update(self):
        pass


def service(*consoles, device_id=None) -> NintendoService:
    svc = NintendoService("token", device_id)
    svc._parental = FakeParental(*consoles)
    return svc


def run(svc: NintendoService, minutes):
    asyncio.run(svc._apply_limit(minutes))


def test_snapshot_limit_and_blocked():
    s = snapshot(FakeConsole(limit=60, played=20))
    assert (s["limit_min"], s["remaining_min"], s["played_min"], s["blocked"]) == (60, 40, 20, False)
    s = snapshot(FakeConsole(limit=0, forced=True, played=0))
    assert s["blocked"] is True and s["limit_min"] == 0
    s = snapshot(FakeConsole(limit=-1))
    assert s["limit_min"] is None and s["remaining_min"] is None
    s = snapshot(FakeConsole(limit=0, forced=True, extra=30))
    assert s["blocked"] is False and s["extra_min"] == 30


def test_block_sets_suspension_then_zero():
    c = FakeConsole(limit=60, forced=False)
    svc = service(c)
    run(svc, 0)
    assert c.calls == [("mode", _RestrictionMode.FORCED_TERMINATION), ("limit", 0)]
    assert svc.status()["console"]["blocked"] is True


def test_limit_cancels_extra_time_first():
    c = FakeConsole(limit=0, forced=True, extra=30)
    svc = service(c)
    run(svc, 120)
    assert c.calls == ["cancel_extra", ("limit", 120)]
    assert svc.status()["console"]["limit_min"] == 120


def test_no_limit():
    c = FakeConsole(limit=60, forced=True)
    run(service(c), None)
    assert c.calls == [("limit", -1)]


@pytest.mark.parametrize("bad", [-1, 361, 1.5, "60"])
def test_set_limit_rejects_bad_values(bad):
    with pytest.raises(ValueError):
        NintendoService("token").set_limit(bad)


def test_several_consoles_need_device_id():
    svc = service(FakeConsole(), FakeConsole())
    with pytest.raises(Exception, match="NINTENDO_DEVICE_ID"):
        run(svc, 0)
    svc = service(FakeConsole(), FakeConsole(), device_id="dev11")
    run(svc, 30)
    assert svc._parental.devices["dev11"].limit_time == 30


def test_config_reads_nintendo_settings():
    cfg = Config.from_env({"NINTENDO_SESSION_TOKEN": " tok ", "NINTENDO_MAC": "AA:BB:CC:DD:EE:FF, 11:22:33:44:55:66"})
    assert cfg.nintendo_session_token == "tok" and cfg.nintendo_device_id is None
    assert cfg.nintendo_macs == {"aa:bb:cc:dd:ee:ff", "11:22:33:44:55:66"}
    assert Config.from_env({}).nintendo_session_token is None


def test_snapshot_end_time():
    s = snapshot(FakeConsole(limit=60, played=20), now=1000.0)
    assert s["ends_at"] == 1000.0 + 40 * 60
    assert snapshot(FakeConsole(limit=0, forced=True, played=0), now=1.0)["ends_at"] is None
    assert snapshot(FakeConsole(limit=-1), now=1.0)["ends_at"] is None


def test_command_lifecycle_received_on_sync(monkeypatch):
    import pchome_agent.nintendo as nmod
    c = FakeConsole(limit=60, forced=True, played=0)
    c.last_sync = 50.0
    svc = service(c)
    monkeypatch.setattr(nmod.time, "time", lambda: 1000.0)
    svc._begin("Bloquer", "limit")
    with pytest.raises(nmod.NintendoBusy):
        svc._begin("Débloquer", "limit")                   # one command at a time
    svc._end(True)
    assert svc.waiting and svc.command["status"] == "accepted"
    svc._track(c, snapshot(c))
    assert svc.command["status"] == "accepted"              # console not synced yet
    c.last_sync = 1010.0
    svc._track(c, snapshot(c))
    assert svc.command["status"] == "received" and svc.command["done_ts"] == 1010.0 and not svc.waiting


def test_command_no_answer_and_cancel(monkeypatch):
    import pchome_agent.nintendo as nmod
    c = FakeConsole(limit=0, forced=True)
    c.last_sync = 1.0
    svc = service(c)
    svc._begin("Débloquer", "limit")
    svc._end(True)
    svc.cancel_wait()
    assert svc.command["status"] == "abandoned" and not svc.waiting
    svc._begin("Débloquer", "limit")                       # allowed again
    svc._end(True)
    monkeypatch.setattr(nmod.time, "time", lambda: svc.command["sent_ts"] + nmod.CONSOLE_WAIT_S + 1)
    svc._track(c, snapshot(c))
    assert svc.command["status"] == "no_answer"


class FakeApi:
    def __init__(self):
        self.sent = []

    async def async_update_play_timer(self, device_id, regs):
        self.sent.append((device_id, regs))


def test_relaunch_sends_saved_settings_unchanged(monkeypatch):
    import pchome_agent.nintendo as nmod
    c = FakeConsole(limit=0, forced=True)
    c.last_sync = 1.0
    c._api = FakeApi()
    c.parental_control_settings = {"playTimerRegulations": {"timerMode": "DAILY"}}
    svc = service(c)
    clock = [1000.0]
    monkeypatch.setattr(nmod.time, "time", lambda: clock[0])
    svc._begin("Débloquer", "limit")
    svc._end(True)
    asyncio.run(svc._maybe_nudge(c))
    assert c._api.sent == []                                  # too early
    clock[0] += 21
    asyncio.run(svc._maybe_nudge(c))
    asyncio.run(svc._maybe_nudge(c))                          # once per step only
    assert c._api.sent == [("dev1", {"timerMode": "DAILY"})] and svc.command["nudges"] == 1
    clock[0] += 70
    asyncio.run(svc._maybe_nudge(c))
    clock[0] += 500
    asyncio.run(svc._maybe_nudge(c))                          # no more than len(NUDGE_AFTER_S)
    assert len(c._api.sent) == 2
    assert c.calls == []                                      # never a new extra time / limit change


def _threaded(svc):
    import threading
    svc._loop = asyncio.new_event_loop()
    threading.Thread(target=svc._loop.run_forever, daemon=True).start()
    return svc


def test_set_allowed_is_no_limit_or_zero():
    """0.21: the equipment's state, written as is (no more modes nor « +N » on Nintendo's side)."""
    c = FakeConsole(limit=60, forced=False, played=10)
    svc = _threaded(service(c))
    svc.set_allowed(False)
    assert c.calls == [("mode", _RestrictionMode.FORCED_TERMINATION), ("limit", 0)]
    assert svc.command["label"] == "Bloquer" and svc.command["status"] == "accepted"
    with pytest.raises(NintendoError):
        svc.set_allowed(True)                  # one command at a time, until the console has it
    svc.cancel_wait()
    svc.set_allowed(True)
    assert c.calls[-1] == ("limit", -1) and svc.command["label"] == "Débloquer"
    assert "mode" not in svc.status() and "extra_choices" not in svc.status()
    svc._loop.call_soon_threadsafe(svc._loop.stop)


def test_refused_write_is_reported():
    class Refusing(FakeConsole):
        async def update_max_daily_playtime(self, minutes):
            raise RuntimeError("HTTP 400 update_required")
    svc = _threaded(service(Refusing(limit=-1)))
    with pytest.raises(NintendoError, match="update_required"):
        svc.set_allowed(False)
    assert svc.command["status"] == "refused" and not svc.waiting
    svc._loop.call_soon_threadsafe(svc._loop.stop)


def test_commands_are_journaled():
    c = FakeConsole(limit=0, forced=True, played=0)
    c.last_sync = 1.0
    events = []
    svc = NintendoService("token", on_event=lambda level, msg: events.append((level, msg)))
    svc._parental = FakeParental(c)
    svc._begin("Débloquer", "limit")
    svc._end(True)
    c.last_sync = svc.command["sent_ts"] + 3
    svc._track(c, snapshot(c))
    assert [l for l, _ in events] == ["info", "ok", "ok"]
    assert "envoi" in events[0][1] and "accepté" in events[1][1] and "reçu par la console" in events[2][1]


