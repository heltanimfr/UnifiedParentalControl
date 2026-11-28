"""Enforcer: decisions (pure), guards, modes, and the exact request sent to the box."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from pchome_agent.enforcer import Enforcer, plan, scheduler_is_cut_all_day
from pchome_agent.profiles import Profile, Window
from pchome_agent.store.db import Store
from test_bbox_client import FakeBox  # noqa: F401  (fixture helper)
from test_models_activity import hosts

TZ = ZoneInfo("Europe/Paris")
SAT_1530 = datetime(2026, 11, 14, 15, 30, tzinfo=TZ)
MON_1000 = datetime(2026, 11, 16, 10, 0, tzinfo=TZ)
ENFANT = Profile(0, "Enfant", False, (Window(5, 900, 960), Window(6, 960, 1080)))
CUT_ALL_DAY = {"enable": 1, "savedRules": [
    {"id": 1, "enable": 1, "intervals": "00:00,24:00", "occurency": "1,2,3,4,5,6,0"},
    {"id": 4, "enable": 0, "intervals": "04:00,20:00", "occurency": "1,2,3,4,5,6,0"}]}


def H(mac, enable):
    return {"mac": mac, "parental_enable": enable}


OPEN = Profile(1, "Pas de restriction", True, system=1)
CLOSED = Profile(3, "Pas d'internet", False, system=2)


def test_plan_decisions():
    profiles = {1: OPEN, 2: ENFANT, 3: CLOSED}
    assign = {"kid": 2, "prot": 2, "free": 1}
    box = [H("kid", False), H("prot", True), H("new", False), H("free", True)]
    acts = {a.mac: a for a in plan(box, profiles, assign, 1, 3, frozenset({"prot"}), MON_1000, full=False)}
    assert acts["kid"].enable is True                 # Monday: outside windows -> cut
    assert acts["prot"].enable is False               # protected always freed
    assert acts["new"].enable is True and "par défaut" in acts["new"].reason   # no choice -> no Internet
    assert acts["free"].enable is False               # « Pas de restriction »
    # Saturday 15:30 the kid is allowed and already free -> nothing unless full rewrite
    assert plan([H("kid", False)], profiles, {"kid": 2}, 1, 3, frozenset(), SAT_1530, full=False) == []
    full = {a.mac: a.enable for a in plan([H("kid", False), H("new", True)], profiles, {"kid": 2}, 1, 3,
                                          frozenset(), SAT_1530, full=True)}
    assert full == {"kid": False, "new": True}        # full rewrite covers every device


def test_scheduler_check():
    assert scheduler_is_cut_all_day(CUT_ALL_DAY)
    assert not scheduler_is_cut_all_day({**CUT_ALL_DAY, "enable": 0})
    only_4 = {"enable": 1, "savedRules": [{"id": 4, "enable": 1, "intervals": "04:00,20:00", "occurency": "1,2,3,4,5,6,0"}]}
    assert not scheduler_is_cut_all_day(only_4)
    weekdays = {"enable": 1, "savedRules": [{"id": 1, "enable": 1, "intervals": "00:00,24:00", "occurency": "1,2,3,4,5"}]}
    assert not scheduler_is_cut_all_day(weekdays)


class FakeClient:
    def __init__(self, sched=CUT_ALL_DAY, fail=None):
        self.sched, self.fail, self.writes = sched, fail, []

    def scheduler(self):
        return self.sched

    def set_host_control(self, mac, enable):
        if mac == self.fail:
            raise RuntimeError("box said no")
        self.writes.append((mac, enable))


def _setup():
    st = Store(":memory:")
    hs = hosts()
    st.record_hosts(1000.0, hs)
    pid = st.save_profile(ENFANT)
    kid = next(h.mac for h in hs if not h.parental_enable)
    st.assign(kid, pid)
    free = [h.mac for h in hs if h.parental_enable and h.mac != kid]   # under box control in the fixture
    for m in free:
        st.assign(m, st.parents_id())                          # « Pas de restriction » -> must be freed
    return st, kid, free


@pytest.mark.parametrize("mode", ["off", "dry"])
def test_off_and_dry_never_write(mode):
    st, kid, stray = _setup()
    c = FakeClient()
    e = Enforcer(c, st, frozenset(), lambda: MON_1000, mode=mode)
    acts = e.run_once()
    assert c.writes == []
    if mode == "dry":
        assert any(a.mac == kid and a.enable for a in acts)
        assert {a["result"] for a in st.actions(100)} == {"simulation"}
    else:
        assert acts == [] and st.actions(100) == []


def test_on_writes_and_updates_cache_then_only_rewrites():
    st, kid, stray = _setup()
    c = FakeClient()
    e = Enforcer(c, st, frozenset(), lambda: MON_1000, mode="on", full_s=3600)
    e.run_once()
    assert (kid, True) in c.writes
    assert all((m, False) in c.writes for m in stray)          # strays freed
    assert e.scheduler_ok and e.last_error is None
    c.writes.clear()
    e.run_once()                                               # cache updated: nothing differs, no full yet
    assert c.writes == []
    log = st.actions(100)
    assert any(a["mac"] == kid and a["cut"] and a["result"] == "ok" for a in log)


def test_protected_is_never_cut_and_bad_scheduler_blocks_everything():
    st, kid, stray = _setup()
    c = FakeClient()
    Enforcer(c, st, frozenset({kid}), lambda: MON_1000, mode="on").run_once()
    assert (kid, True) not in c.writes and (kid, False) in c.writes
    c2 = FakeClient(sched={"enable": 1, "savedRules": []})
    e2 = Enforcer(c2, st, frozenset(), lambda: MON_1000, mode="on")
    assert e2.run_once() == [] and c2.writes == [] and e2.scheduler_ok is False and e2.last_error


def test_one_failure_does_not_stop_the_others():
    st, kid, stray = _setup()
    c = FakeClient(fail=kid)
    e = Enforcer(c, st, frozenset(), lambda: MON_1000, mode="on")
    e.run_once()
    assert all((m, False) in c.writes for m in stray)
    assert kid in (e.last_error or "")
    assert any(a["mac"] == kid and a["result"].startswith("échec") for a in st.actions(100))


def test_bad_mode_refused():
    with pytest.raises(ValueError):
        Enforcer(FakeClient(), Store(":memory:"), frozenset(), lambda: MON_1000, mode="yes")


def test_console_override_replaces_profile_but_not_protection():
    profiles = {1: Profile(1, "open", True, (), system=1), 3: Profile(3, "closed", False, (), system=2)}
    rules = {"sw": (True, "console : 30 min de jeu restantes"), "prot": (False, "console bloquée")}
    acts = {a.mac: a for a in plan([H("sw", True), H("prot", False), H("kid", False)], profiles, {}, 1, 3,
                                   frozenset({"prot"}), MON_1000, full=True, override=rules.get)}
    assert acts["sw"].enable is False and "console" in acts["sw"].reason       # opened by the console rule
    assert acts["prot"].enable is False and "protégé" in acts["prot"].reason   # protection wins
    assert acts["kid"].enable is True                                          # no rule: profile (default closed)
