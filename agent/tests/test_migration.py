"""Start-up migration 0.20 -> 0.21 on a synthetic database: console modes become plannings,
« +N » running becomes a timer, TV and phones keep their planning and timer, the Switch's
MACs are grouped; idempotent; history untouched."""
from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from pchome_agent.api import Ctx, build_usage
from pchome_agent.config import Config
from pchome_agent.profiles import Profile, Window
from pchome_agent.runtime import Runtime
from pchome_agent.store.db import Store
from pchome_agent.store.migrate import LEGACY, MARK, migrate_to_equipment
from test_models_activity import hosts
from test_runtime import FakeClient, FakeEnforcer, FakeNintendo

TZ = ZoneInfo("Europe/Paris")
NOW = datetime(2026, 11, 23, 15, 0, tzinfo=TZ).timestamp()
TODAY = "2026-11-23"
SW = ["02:00:00:00:00:0a", "02:00:00:00:00:0b"]
PS, TV, PH_A, PH_B = "02:00:00:00:00:13", "02:00:00:00:00:01", "02:00:00:00:00:0d", "02:00:00:00:00:0e"
HISTORY = ("actions", "presence", "extra_grants", "samples", "hosts", "assignments", "profiles")


def legacy_db(path: str, **over) -> tuple[Store, dict[str, int]]:
    """A database as 0.20 left it (settings keys of 0.20, history rows)."""
    s = Store(path)
    s.record_hosts(NOW - 3600, hosts())
    s.set_nickname(PH_A, "Phone A")
    tv_pid = s.save_profile(Profile(0, "TV", False, (Window(0, 18 * 60, 20 * 60),)))
    kid_pid = s.save_profile(Profile(0, "Enfant", False, (Window(5, 15 * 60, 16 * 60),)))
    s.assign(PH_A, kid_pid)
    s.assign(TV, tv_pid)
    settings = {
        "nintendo_macs": ",".join(SW),
        "console_mode": json.dumps({"mode": "extra", "day": TODAY, "ts": NOW - 600}),
        "ps4_macs": PS,
        "ps4_mode": json.dumps({"mode": "blocked", "day": "2026-11-15", "ts": NOW - 86400}),
        "tv_macs": TV, "tv_profile_id": str(tv_pid), "tv_extra": json.dumps({"until": NOW + 900}),
        "phone_macs": f"{PH_A},{PH_B}",
        "phone_extra": json.dumps({PH_A: NOW + 300, PH_B: NOW - 50}),
    }
    settings.update(over)
    s.set_settings({k: v for k, v in settings.items() if v is not None})
    s.record_grant("switch", 30, ts=NOW - 600)          # the « +30 min » behind console_mode extra
    s.record_grant("tv", 60, ts=NOW - 2700)
    s.record_action(NOW - 100, TV, True, "planning TV : coupé", "ok")
    s.add_presence(int(NOW // 3600), {TV: 1200.0})
    s.record_event("switch", "ok", "« +30 min » accepté par Nintendo", ts=NOW - 600)
    return s, {"tv": tv_pid, "kid": kid_pid}


def counts(s: Store) -> dict[str, int]:
    return {t: s._db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in HISTORY}


def test_migration_of_a_020_database(tmp_path):
    s, pids = legacy_db(str(tmp_path / "db.sqlite"))
    before, events = counts(s), len(s.events())
    old_settings = s.settings()
    created = migrate_to_equipment(s, tz="Europe/Paris", now=NOW)
    assert len(created) == 5
    eq = {e["name"]: e for e in s.equipments()}
    sw = eq["Nintendo Switch"]
    assert sw["platform"] == "nintendo" and sw["macs"] == SW                     # MACs grouped
    assert sw["profile_id"] == s.closed_id() and sw["timer_until"] == NOW - 600 + 1800   # +N -> timer
    assert sw["platform_state"] is None                  # written again (no limit) at the first sync
    ps = eq["PlayStation 4"]
    assert ps["profile_id"] == s.closed_id() and ps["timer_until"] is None and ps["platform_state"] == "blocked"
    tv = eq["TV"]
    assert tv["macs"] == [TV] and tv["profile_id"] == pids["tv"] and tv["timer_until"] == NOW + 900
    a, b = eq["Phone A"], eq["device-14"]
    assert a["macs"] == [PH_A] and a["profile_id"] == pids["kid"] and a["timer_until"] == NOW + 300
    assert b["profile_id"] == s.closed_id() and b["timer_until"] is None          # timer already over
    assert counts(s) == before and len(s.events()) == events + 1                 # history kept (+1 event)
    after = s.settings()
    assert all(after[k] == v for k, v in old_settings.items())                   # 0.20 keys untouched
    assert after[MARK] == "1" and json.loads(after[LEGACY]) == {"switch": sw["id"], "ps4": ps["id"], "tv": tv["id"]}


def test_migration_is_idempotent(tmp_path):
    path = str(tmp_path / "db.sqlite")
    s, _ = legacy_db(path)
    assert len(migrate_to_equipment(s, now=NOW)) == 5
    assert migrate_to_equipment(s, now=NOW) == []
    s2 = Store(path)                                     # restart: schema and data kept, nothing re-created
    r = Runtime(Config.from_env({"BBOX_PASSWORD": "pw", "NINTENDO_MAC": "02:00:00:00:00:99"}), s2,
                FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo())
    r.apply_all()
    assert len(s2.equipments()) == 5
    assert all("02:00:00:00:00:99" not in e["macs"] for e in s2.equipments())


def test_unlocked_console_gets_no_restriction(tmp_path):
    s, _ = legacy_db(str(tmp_path / "db.sqlite"),
                     console_mode=json.dumps({"mode": "unlocked", "day": "2026-11-20", "ts": NOW - 9e5}),
                     ps4_mode=json.dumps({"mode": "unlocked", "day": TODAY, "ts": NOW - 600, "bonus_min": 30}))
    migrate_to_equipment(s, now=NOW)
    eq = {e["platform"]: e for e in s.equipments() if e["platform"] != "none"}
    assert eq["nintendo"]["profile_id"] == s.parents_id() and eq["nintendo"]["platform_state"] == "allowed"
    assert eq["ps4"]["profile_id"] == s.parents_id() and eq["ps4"]["timer_until"] == NOW + 1200


def test_added_time_of_another_day_is_not_carried(tmp_path):
    s, _ = legacy_db(str(tmp_path / "db.sqlite"),
                     console_mode=json.dumps({"mode": "extra", "day": "2026-11-22", "ts": NOW - 86400}))
    migrate_to_equipment(s, now=NOW)
    sw = next(e for e in s.equipments() if e["platform"] == "nintendo")
    # no timer, state unknown: the first platform sync blocks it (its planning)
    assert sw["timer_until"] is None and sw["platform_state"] is None and sw["profile_id"] == s.closed_id()


def test_fresh_database_creates_nothing(tmp_path):
    s = Store(str(tmp_path / "db.sqlite"))
    assert migrate_to_equipment(s, now=NOW) == []
    assert s.equipments() == [] and s.settings()[MARK] == "1"


def test_old_grants_counted_on_the_migrated_equipment(tmp_path):
    s, _ = legacy_db(str(tmp_path / "db.sqlite"))
    migrate_to_equipment(s, now=NOW)
    tv = next(e for e in s.equipments() if e["name"] == "TV")
    s.record_grant(f"eq:{tv['id']}", 30, ts=NOW - 60)
    out = build_usage(s, "24h", now=NOW, ctx=Ctx())
    per = {e["name"]: e for e in out["equipment"]}
    assert per["TV"]["minutes"] == 90 and per["TV"]["count"] == 2              # 0.20 'tv' row + 0.21 row
    assert per["Nintendo Switch"]["minutes"] == 30
    assert out["added_total"] == 120 and out["added"]["tv"] == {"minutes": 60, "count": 1}


def test_interrupted_migration_leaves_the_020_database(tmp_path, monkeypatch):
    """Review M1: one transaction; a failure leaves nothing half-done and the next start migrates."""
    import types
    from pchome_agent.store import db as dbmod
    path = str(tmp_path / "db.sqlite")
    s, _ = legacy_db(path)
    real = dbmod.json

    def boom(*a, **k):
        raise RuntimeError("stopped")
    monkeypatch.setattr(dbmod, "json", types.SimpleNamespace(dumps=boom, loads=real.loads))
    try:
        migrate_to_equipment(s, now=NOW)
    except RuntimeError:
        pass
    monkeypatch.setattr(dbmod, "json", real)
    s2 = Store(path)
    assert s2.equipments() == [] and MARK not in s2.settings()
    assert len(migrate_to_equipment(s2, now=NOW)) == 5


def test_long_names_cut_to_thirty_characters(tmp_path):
    """Review M2: the page takes 1 to 30 characters."""
    s, _ = legacy_db(str(tmp_path / "db.sqlite"))
    s.set_nickname(PH_A, "A" * 40)
    s.set_nickname(PH_B, "A" * 40)
    migrate_to_equipment(s, now=NOW)
    names = sorted(e["name"] for e in s.equipments() if e["platform"] == "none" and e["name"] != "TV")
    assert all(len(n) <= 30 for n in names) and len(set(names)) == 2


def test_old_phone_grants_follow_their_phone(tmp_path):
    """Review M3: two phones; the 0.20 grants (no MAC) are matched by their journal line."""
    s, _ = legacy_db(str(tmp_path / "db.sqlite"))
    s.record_grant("phone", 60, ts=NOW - 900)
    s.record_event("phone", "ok", "téléphone Phone A : +60 min, Internet ouvert jusqu'à 15:45", ts=NOW - 900)
    s.record_grant("phone", 30, ts=NOW - 400)
    s.record_event("phone", "ok", "téléphone device-14 : +30 min, Internet ouvert jusqu'à 15:23", ts=NOW - 400)
    migrate_to_equipment(s, now=NOW)
    per = {e["name"]: e for e in build_usage(s, "24h", now=NOW, ctx=Ctx())["equipment"]}
    assert per["Phone A"]["minutes"] == 60 and per["device-14"]["minutes"] == 30
