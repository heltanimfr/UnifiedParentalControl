"""The single engine (0.21): allowed = timer running OR planning open, applied to the box
(every MAC) and to the platform (Nintendo, PS4), written only when the state changes."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from pchome_agent import runtime as rt
from pchome_agent.api import Ctx
from pchome_agent.config import Config
from pchome_agent.equipment import MAX_TIMER_S, decide, new_timer
from pchome_agent.profiles import Profile, Window
from pchome_agent.runtime import Runtime
from pchome_agent.store.db import Store
from test_models_activity import hosts
from test_runtime import FakeClient, FakeEnforcer

TZ = ZoneInfo("Europe/Paris")
EVENING = Profile(9, "Soir", False, tuple(Window(d, 18 * 60, 20 * 60) for d in range(7)))
CLOSED = Profile(2, "Pas d'internet", False, (), system=2)
SW1, SW2, PS = "02:00:00:00:00:a1", "02:00:00:00:00:a2", "02:00:00:00:00:b1"
ENV = {"BBOX_PASSWORD": "pw", "NINTENDO_MAC": f"{SW1},{SW2}", "PS4_MAC": PS, "ENFORCE": "on"}


def at(h: int, m: int = 0, day: int = 23) -> float:
    return datetime(2026, 11, day, h, m, tzinfo=TZ).timestamp()


# -- pure rule ----------------------------------------------------------------
def test_timer_or_planning():
    d = decide(EVENING, None, at(12), TZ)
    assert (d.allowed, d.by, d.until) == (False, "planning", at(18))
    d = decide(EVENING, None, at(19), TZ)
    assert (d.allowed, d.until) == (True, at(20))
    d = decide(EVENING, at(13), at(12), TZ)                     # timer running beats the planning
    assert (d.allowed, d.by, d.until) == (True, "timer", at(13)) and "13:00" in d.reason
    assert decide(EVENING, at(12), at(12), TZ).by == "planning"  # timer over: planning again


def test_timer_goes_on_after_midnight():
    until = new_timer(None, at(23, 30), 60)                     # +1 h at 23:30
    assert until == at(0, 30, day=24)
    assert decide(CLOSED, until, at(0, 15, day=24), TZ).allowed is True
    d = decide(CLOSED, until, at(0, 31, day=24), TZ)
    assert d.allowed is False and d.by == "planning"


def test_new_timer_adds_up_and_is_capped():
    assert new_timer(None, 1000.0, 30) == 1000.0 + 1800
    assert new_timer(5000.0, 1000.0, 30) == 5000.0 + 1800       # added to the time running
    assert new_timer(1000.0 + MAX_TIMER_S, 1000.0, 180) == 1000.0 + MAX_TIMER_S


# -- platforms ------------------------------------------------------------------
class FakeNin:
    """Nintendo manager: a reading that follows what is written, fresh unless last_ok_ts is set."""
    configured = True

    def __init__(self, clock):
        self.clock, self.writes, self.waiting = clock, [], False
        self.console = {"name": "Switch", "limit_min": 0, "played_min": 5}
        self.last_ok_ts, self.last_error, self.refuse = None, None, None
        self.on_event = None

    def apply(self, token, device_id):
        pass

    def status(self):
        ok = self.clock["t"] if self.last_ok_ts is None else self.last_ok_ts
        return {"configured": True, "console": dict(self.console) if self.console else None, "last_ok_ts": ok,
                "last_error": self.last_error, "command": None}

    def set_allowed(self, allowed, today_min=None):
        if self.refuse:
            raise RuntimeError(self.refuse)
        self.writes.append(allowed)
        self.console["limit_min"] = None if allowed else 0
        return self.status()


class FakePS4:
    def __init__(self, clock):
        self.clock, self.writes, self.waiting = clock, [], False
        self.today, self.peeks, self.statuses, self.refreshes, self.read_age = [], 0, 0, 0, 0
        self.child = {"name": "Child", "limit_min": 0, "used_min": 0}
        self.tokens_get = self.tokens_set = self.member_get = self.member_set = self.on_event = None

    configured = True

    def apply(self):
        pass

    def status(self):
        self.statuses += 1
        return self.peek(count=False)

    def peek(self, count=True):
        self.peeks += count
        return {"configured": True, "child": dict(self.child), "last_ok_ts": self.clock["t"] - self.read_age,
                "last_error": None, "needs_reconnect": False, "unlock_min": 240}

    def refresh(self):
        self.refreshes += 1

    def set_allowed(self, allowed, today_min=None):
        self.writes.append(allowed)
        self.today.append(today_min)
        self.child["limit_min"] = (today_min or 240) if allowed else 0
        return self.peek(count=False)


@pytest.fixture
def env(monkeypatch):
    clock = {"t": at(12)}
    monkeypatch.setattr(rt.time, "time", lambda: clock["t"])
    store = Store(":memory:")
    store.record_hosts(1.0, hosts())
    nin, ps4 = FakeNin(clock), FakePS4(clock)
    r = Runtime(Config.from_env(ENV), store, FakeClient(), Ctx(), FakeEnforcer(), nin, ps4)
    r.apply_all()
    sw = next(e for e in store.equipments() if e["platform"] == "nintendo")
    p4 = next(e for e in store.equipments() if e["platform"] == "ps4")
    return r, store, nin, ps4, sw["id"], p4["id"], clock


def test_switch_macs_grouped_and_following_one_rule(env):
    r, store, _, _, sw, _, _ = env
    assert store.equipment(sw)["macs"] == [SW1, SW2]
    assert r.equipment_rule(SW1)[0] is False and r.equipment_rule(SW2)[0] is False
    r.equipment_add(sw, 30)
    assert r.equipment_rule(SW1)[0] is True and r.equipment_rule(SW2)[0] is True


def test_platform_written_only_on_state_change(env):
    r, store, nin, ps4, sw, p4, _ = env
    r.sync_platforms()                         # state never written yet: written once
    assert nin.writes == [False] and ps4.writes == [False]
    r.sync_platforms()
    r.sync_platforms()
    assert nin.writes == [False] and ps4.writes == [False]     # no change: nothing more
    assert store.equipment(sw)["platform_state"] == "blocked"


def test_plus_n_unlocks_then_the_end_of_the_timer_blocks_again(env):
    r, store, nin, ps4, sw, p4, clock = env
    r.sync_platforms()
    r.equipment_add(sw, 30)
    r.equipment_add(p4, 60)
    r.sync_platforms()
    assert nin.writes == [False, True] and ps4.writes == [False, True]   # Nintendo: no limit; PS4: 4 h/day
    clock["t"] += 31 * 60                      # Switch timer over: its planning (« Pas d'internet ») again
    r.sync_platforms()
    assert nin.writes == [False, True, False] and ps4.writes == [False, True]
    clock["t"] += 30 * 60
    r.sync_platforms()
    assert ps4.writes == [False, True, False]
    assert any("fin du temps additionnel" in e["message"] and e["source"] == "switch" for e in store.events())


def test_planning_drives_the_platform(env):
    r, store, nin, _, sw, _, clock = env
    pid = store.save_profile(Profile(0, "Soir", False, EVENING.windows))
    r.set_equipment_profile(sw, pid)
    r.sync_platforms()
    assert nin.writes == [False]
    clock["t"] = at(18, 1)
    r.sync_platforms()
    assert nin.writes == [False, True] and r.equipment_rule(SW1)[0] is True


def test_no_platform_write_when_unknown_stale_or_in_error(env):
    """Platform down: no write, the Wi-Fi still follows the planning, the error is on the card."""
    r, store, nin, _, sw, _, clock = env
    nin.last_error = "HTTP 400 update_required"
    r.equipment_add(sw, 30)
    r.sync_platforms()
    assert nin.writes == []
    assert r.equipment_rule(SW1)[0] is True                       # the box follows the equipment anyway
    st = next(e for e in r.equipment_status() if e["id"] == sw)
    assert st["platform_view"]["error"] == "HTTP 400 update_required" and not st["platform_view"]["healthy"]
    nin.last_error = None
    nin.last_ok_ts = clock["t"] - rt.NINTENDO_FRESH_S - 1          # stale reading
    r.sync_platforms()
    assert nin.writes == []
    nin.last_ok_ts, nin.console = clock["t"], None                 # never read
    r.sync_platforms()
    assert nin.writes == []


def test_nintendo_waiting_keeps_the_console_online_and_writes_nothing(env):
    r, _, nin, _, sw, _, _ = env
    nin.waiting = True
    r.sync_platforms()
    assert nin.writes == []
    allowed, reason = r.equipment_rule(SW1)
    assert allowed is True and "synchronisation" in reason


def test_ps4_wifi_open_even_when_blocked(env):
    r, _, _, ps4, _, p4, _ = env
    r.sync_platforms()
    assert ps4.writes == [False]
    assert r.equipment_rule(PS)[0] is True


def test_block_reasserted_when_the_platform_reads_otherwise(env):
    r, store, nin, _, sw, _, clock = env
    r.sync_platforms()
    assert nin.writes == [False]
    nin.console["limit_min"] = None              # someone unlocked it in Nintendo's app
    clock["t"] += 60
    nin.last_ok_ts = clock["t"]
    r.sync_platforms()
    assert nin.writes == [False]                  # not before REASSERT_S
    clock["t"] += rt.REASSERT_S
    nin.last_ok_ts = clock["t"]
    r.sync_platforms()
    assert nin.writes == [False, False]
    assert any("blocage rétabli" in e["message"] for e in store.events())


def test_refused_write_retried_later_and_shown(env):
    r, store, nin, _, sw, _, clock = env
    nin.refuse = "HTTP 409 conflict"
    r.sync_platforms()
    assert store.equipment(sw)["platform_state"] is None
    st = next(e for e in r.equipment_status() if e["id"] == sw)
    assert "409" in st["platform_view"]["error"]
    nin.refuse = None
    r.sync_platforms()
    assert nin.writes == []                       # waits RETRY_S
    clock["t"] += rt.RETRY_S
    nin.last_ok_ts = clock["t"]
    r.sync_platforms()
    assert nin.writes == [False] and store.equipment(sw)["platform_state"] == "blocked"


def test_new_child_account_or_console_is_written_again(env):
    r, store, nin, _, sw, _, _ = env
    r.sync_platforms()
    r.update_nintendo("other-console")
    assert store.equipment(sw)["platform_state"] is None
    r.sync_platforms()
    assert nin.writes == [False, False]


def test_deleted_planning_falls_back_to_no_internet(env):
    r, store, _, _, sw, _, clock = env
    pid = store.save_profile(Profile(0, "Soir", False, EVENING.windows))
    r.set_equipment_profile(sw, pid)
    clock["t"] = at(19)
    assert r.equipment_rule(SW1)[0] is True
    store.delete_profile(pid)
    assert store.equipment(sw)["profile_id"] is None
    allowed, reason = r.equipment_rule(SW1)
    assert allowed is False and "Pas d'internet" in reason


def test_platform_change_resets_the_written_state(env):
    r, store, _, _, sw, _, _ = env
    r.sync_platforms()
    assert store.equipment(sw)["platform_state"] == "blocked"
    store.save_equipment(sw, "Nintendo Switch", "none", None, [SW1, SW2])
    assert store.equipment(sw)["platform_state"] is None


def test_enforcer_cuts_and_opens_every_mac_of_the_equipment(env):
    from pchome_agent.enforcer import plan
    r, store, _, _, _, _, _ = env
    macs = ["02:00:00:00:00:0d", "02:00:00:00:00:0e"]
    eid = r.save_equipment(0, {"name": "Téléphone", "macs": macs})["id"]

    def acts():
        profiles = {p.id: p for p in store.profiles()}
        out = plan(store.hosts(), profiles, store.assignments(), store.parents_id(), store.closed_id(),
                   frozenset(), r.ctx.now(), full=True, override=r.equipment_rule)
        return {a.mac: a for a in out if a.mac in macs}
    assert all(a.enable for a in acts().values()) and len(acts()) == 2          # cut (planning closed)
    r.equipment_add(eid, 30)
    got = acts()
    assert all(not a.enable for a in got.values()) and "temps additionnel" in got[macs[1]].reason


def test_sync_thread_stops():
    import threading
    store = Store(":memory:")
    r = Runtime(Config.from_env({"BBOX_PASSWORD": "pw"}), store, FakeClient(), Ctx(), FakeEnforcer(), None)
    r.apply_all()
    t = threading.Thread(target=r.run_sync, daemon=True)
    t.start()
    r.stop_sync()
    t.join(timeout=5)
    assert not t.is_alive()


def test_migration_gives_unique_names(tmp_path):
    from pchome_agent.store.migrate import migrate_to_equipment
    s = Store(str(tmp_path / "db.sqlite"))
    s.record_hosts(1.0, hosts())
    for m in ("02:00:00:00:00:0d", "02:00:00:00:00:0e"):
        s.set_nickname(m, "Téléphone")
    s.set_settings({"phone_macs": "02:00:00:00:00:0d,02:00:00:00:00:0e"})
    migrate_to_equipment(s, now=at(12))
    assert sorted(e["name"] for e in s.equipments()) == ["Téléphone", "Téléphone (2)"]


# -- corrections after review (2026-11-28) ---------------------------------------
def test_plus_n_after_four_hours_played_opens_the_ps4(env):
    """Review B1, scenario 1: planning open (4 h/day), 4 h played, Sony signed the child out;
    « +1 h » must write today's override = played + time left (not « nothing to change »)."""
    r, store, _, ps4, _, p4, _ = env
    r.set_equipment_profile(p4, store.parents_id())
    r.sync_platforms()
    assert ps4.writes == [True] and ps4.today == [None]            # planning: 4 h/day, no override
    ps4.child.update(used_min=240, limit_min=240)
    r.equipment_add(p4, 60)
    r.sync_platforms()
    assert ps4.writes == [True, True] and ps4.today[-1] == 300       # 240 played + 60 left
    r.equipment_cancel(p4)                                           # back to the planning: override cleared
    r.sync_platforms()
    assert ps4.writes[-1] is True and ps4.today[-1] is None


def test_plus_n_on_a_closed_planning_does_not_sign_out_at_once(env):
    """Review B1, scenario 2: planning closed, PS4 blocked, 4 h already played today: « +1 h »
    must not write 4 h/day (immediate FORCE_LOGOUT) but played + 1 h."""
    r, _, _, ps4, _, p4, _ = env
    r.sync_platforms()
    assert ps4.writes == [False]
    ps4.child["used_min"] = 240
    r.equipment_add(p4, 60)
    r.sync_platforms()
    assert ps4.writes == [False, True] and ps4.today[-1] == 300 > ps4.child["used_min"]


def test_ps4_override_rewritten_after_midnight(env):
    r, _, _, ps4, _, p4, clock = env
    clock["t"] = at(23, 30)
    r.equipment_add(p4, 60)
    r.sync_platforms()
    assert ps4.writes == [True] and ps4.today == [240]
    clock["t"] = at(0, 5, day=24)                                    # new day at Sony: played 0, override gone
    ps4.child["used_min"] = 0
    r.sync_platforms()
    assert ps4.writes == [True, True] and ps4.today[-1] == 240
    clock["t"] = at(0, 10, day=24)
    r.sync_platforms()
    assert len(ps4.writes) == 2                                      # once per day only


def test_nintendo_limit_cut_elsewhere_during_the_timer_is_rewritten(env):
    r, store, nin, _, sw, _, clock = env
    r.equipment_add(sw, 60)
    r.sync_platforms()
    assert nin.writes == [True]
    nin.console.update(limit_min=30, played_min=20)                  # set in the Nintendo app
    clock["t"] += 60
    r.sync_platforms()
    assert nin.writes == [True]                                      # not before REASSERT_S
    clock["t"] += rt.REASSERT_S
    r.sync_platforms()
    assert nin.writes == [True, True]
    assert any("ouverture rétablie" in e["message"] for e in store.events())


def test_sync_does_not_ask_sony_for_a_reading(env):
    """Review I1: the sync reads the cached PSN state (Sony read every 15 min), never wakes it."""
    r, _, _, ps4, _, _, _ = env
    for _ in range(5):
        r.sync_platforms()
    assert ps4.peeks >= 5 and ps4.statuses == 0 and ps4.refreshes == 0


def test_ps4_reading_asked_when_the_timer_ends_soon(env):
    r, _, _, ps4, _, p4, clock = env
    r.equipment_add(p4, 30)
    ps4.read_age = 600                                               # last PSN reading 10 min old
    r.sync_platforms()
    assert ps4.refreshes == 0                                         # timer far from its end: 15-min pace
    clock["t"] += 26 * 60                                            # 4 min left
    r.sync_platforms()
    assert ps4.refreshes == 1
    ps4.read_age = 30
    r.sync_platforms()
    assert ps4.refreshes == 1                                         # fresh enough: nothing more


def test_service_status_wakes_only_for_the_page():
    from pchome_agent.ps4 import PS4Service
    svc = PS4Service("MID", "ACC")
    svc.status(wake=False)
    assert not svc._wake.is_set()
    svc.status()
    assert svc._wake.is_set()


@pytest.mark.parametrize("mode", ["off", "dry"])
def test_platform_writes_follow_enforce(env, mode):
    """Review I2: off = no platform write; dry = journaled once, no write; on = written."""
    r, store, nin, ps4, sw, _, _ = env
    r.update_enforce(mode)
    r.equipment_add(sw, 30)
    r.sync_platforms()
    r.sync_platforms()
    assert nin.writes == [] and ps4.writes == []
    sims = [e for e in store.events() if e["message"].startswith("simulation : ")]
    assert len(sims) == (2 if mode == "dry" else 0)                  # Switch + PS4, once each
    r.update_enforce("on")
    r.sync_platforms()
    assert nin.writes == [True] and ps4.writes == [False]


def test_ps4_reading_without_limit_is_unknown(env):
    """Review M5: never write when the state read is unknown."""
    r, _, _, ps4, _, p4, _ = env
    ps4.child["limit_min"] = None
    r.sync_platforms()
    assert ps4.writes == []
    st = next(e for e in r.equipment_status() if e["id"] == p4)
    assert st["platform_view"]["error"] == "limite PSN illisible"


def test_deleting_a_console_blocks_it_first(env):
    """Review M7: the console does not stay « no limit » for ever."""
    r, store, nin, _, sw, _, _ = env
    r.equipment_add(sw, 30)
    r.sync_platforms()
    assert nin.writes == [True]
    r.delete_equipment(sw)
    assert nin.writes == [True, False] and store.equipment(sw) is None


# -- corrections after the second review (2026-11-28) -----------------------------
def _hook(ps4, action):
    """The fake PS4 runs `action` once, while the next write is being sent (click during the call)."""
    real = ps4.set_allowed

    def during(allowed, today_min=None):
        ps4.set_allowed = real
        res = real(allowed, today_min)
        action()
        return res
    ps4.set_allowed = during


def test_plus_n_clicked_during_a_write_is_not_lost(env):
    """Review 2, I1-a: « +15 min » then « +1 h » at once (double click): Sony must get 240 + 75."""
    r, store, _, ps4, _, p4, _ = env
    r.set_equipment_profile(p4, store.parents_id())
    r.sync_platforms()
    ps4.child.update(used_min=240, limit_min=240)
    r.equipment_add(p4, 15)
    _hook(ps4, lambda: r.equipment_add(p4, 60))
    r.sync_platforms()
    assert ps4.today[-1] == 255 and store.equipment(p4)["platform_state"] is None   # not recorded
    r.sync_platforms()
    assert ps4.today[-1] == 315 and store.equipment(p4)["platform_state"] == "allowed"


def test_back_to_planning_during_a_write_clears_the_override(env):
    """Review 2, I1-b: « +1 h » then « Revenir au planning » during the call: override removed."""
    r, store, _, ps4, _, p4, _ = env
    r.set_equipment_profile(p4, store.parents_id())
    r.sync_platforms()
    ps4.child.update(used_min=240, limit_min=240)
    r.equipment_add(p4, 60)
    _hook(ps4, lambda: r.equipment_cancel(p4))
    r.sync_platforms()
    assert ps4.today[-1] == 300
    r.sync_platforms()
    assert ps4.writes[-1] is True and ps4.today[-1] is None                         # 4 h/day, no override


def test_refused_write_backs_off_up_to_an_hour_with_one_journal_line(env):
    """Review 2, I2: 5 min, 15 min, then every hour; one journal line for the same error;
    a « +N » (wanted state changed) is sent at once."""
    r, store, nin, _, sw, _, clock = env
    nin.refuse = "HTTP 403 forbidden"
    tries = []

    def attempt():
        before = len([e for e in store.events() if "refusée" in e["message"]])
        r.sync_platforms()
        return len([e for e in store.events() if "refusée" in e["message"]]) - before
    assert attempt() == 1                                   # 1st refusal, journaled
    for step in (rt.RETRY_S, 900, 3600, 3600):
        clock["t"] += step - 1
        r.sync_platforms()
        assert r._fail[sw]["count"] == len(tries) + 1       # not yet
        clock["t"] += 1
        tries.append(attempt())
    assert tries == [0, 0, 0, 0] and r._fail[sw]["count"] == 5   # retried, journaled once only
    nin.refuse = None
    r.equipment_add(sw, 30)                                 # sent at once, not in an hour
    r.sync_platforms()
    assert nin.writes == [True] and sw not in r._fail


def test_dry_run_journals_a_ps4_timer_once(env):
    """Review 2, M3: the override changes every quarter of an hour, the « would write » line not."""
    r, store, _, _, _, p4, clock = env
    r.update_enforce("dry")
    r.equipment_add(p4, 180)
    for _ in range(8):
        r.sync_platforms()
        clock["t"] += 15 * 60
    sims = [e for e in store.events() if e["message"].startswith("simulation : PlayStation 4")]
    assert len(sims) == 1


def test_timer_end_readings_limited_even_when_sony_fails(env):
    """Review 2, M4: at most one PSN reading asked every 2 min near the end of a timer."""
    r, _, _, ps4, _, p4, clock = env
    r.equipment_add(p4, 15)
    ps4.read_age = 10 ** 6                       # last good reading very old (Sony failing)
    clock["t"] += 10 * 60
    for _ in range(8):                           # 4 min, a round every 30 s
        r.sync_platforms()
        clock["t"] += 30
    assert ps4.refreshes == 2


def test_ps4_override_counts_play_since_the_last_reading(env):
    """Review 2, M2: reading 14 min old, child playing: override covers that time too."""
    r, _, _, ps4, _, p4, _ = env
    ps4.child.update(used_min=200, limit_min=240)
    ps4.read_age = 14 * 60
    r.equipment_add(p4, 30)
    r.sync_platforms()
    assert ps4.today[-1] == 255                  # 200 + 14 + 30 = 244 -> 255 (quarter above)


def test_saving_an_equipment_writes_its_platform_again(env):
    """Review 2, M6 (forward again after a rollback): « Enregistrer » re-applies the state."""
    r, store, nin, _, sw, _, _ = env
    r.sync_platforms()
    r.sync_platforms()
    assert nin.writes == [False]
    eq = store.equipment(sw)
    r.save_equipment(sw, {"name": eq["name"], "platform": "nintendo", "profile_id": eq["profile_id"], "macs": []})
    r.sync_platforms()
    assert nin.writes == [False, False]


# -- corrections after the third review (2026-11-28) ------------------------------
def test_planning_changed_during_a_write_is_applied(env):
    """Review 3, N1: planning closed (write « blocked » sent) then reopened during the call:
    the platform must end up allowed, not stay blocked with a stale remembered state."""
    r, store, _, ps4, _, p4, _ = env
    r.set_equipment_profile(p4, store.parents_id())
    r.sync_platforms()
    assert ps4.writes == [True]
    r.set_equipment_profile(p4, store.closed_id())
    _hook(ps4, lambda: r.set_equipment_profile(p4, store.parents_id()))
    r.sync_platforms()
    assert ps4.writes == [True, False] and store.equipment(p4)["platform_state"] is None
    r.sync_platforms()
    assert ps4.writes == [True, False, True] and store.equipment(p4)["platform_state"] == "allowed"


def test_plus_n_during_a_refused_write_goes_at_the_next_round(env):
    """Review 3, N2: the write in progress is refused, but a « +N » came during it: no 5-min delay."""
    r, store, nin, _, sw, _, _ = env
    real = nin.set_allowed

    def refused_during(allowed, today_min=None):
        nin.set_allowed = real
        r.equipment_add(sw, 30)
        raise RuntimeError("HTTP 409 conflict")
    nin.set_allowed = refused_during
    r.sync_platforms()
    assert sw not in r._fail and nin.writes == []
    r.sync_platforms()                                    # same instant: sent at once
    assert nin.writes == [True]


def test_ps4_driver_journals_a_repeated_error_once():
    """Review 3, N3: « envoi » + « en échec » once per identical error, not at every retry."""
    from pchome_agent.ps4 import PS4Error, PS4Service
    events = []
    svc = PS4Service("MID", "ACC", on_event=lambda level, msg: events.append(msg))

    def refuse(fn):
        raise PS4Error("HTTP 429 too many requests")
    svc._run = refuse
    for _ in range(3):
        with pytest.raises(PS4Error):
            svc.set_allowed(False)
    assert len(events) == 2 and "envoi" in events[0] and "en échec" in events[1]
    svc._run = lambda fn: True
    svc.set_allowed(False)
    assert "appliqué" in events[-1]
    svc._run = refuse
    with pytest.raises(PS4Error):
        svc.set_allowed(False)
    assert len(events) == 5                               # retry that succeeds: only « appliqué » ;
    assert "en échec" in events[-1]                       # after a success, a new error is journaled again
