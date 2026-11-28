"""Start-up migration of the 0.20 settings to the equipment of 0.21. Runs once (idempotent).

0.20 kept: a console mode per console (settings console_mode / ps4_mode: blocked, unlocked,
extra), the TV (tv_macs, tv_profile_id, tv_extra) and the children's phones (phone_macs,
phone_extra, one timer per phone). 0.21 turns them into equipment:
- console « Bloquée » -> planning « Pas d'internet »; « Débloquée » -> « Pas de restriction »;
  a « +N » still running -> a timer up to its end (planning « Pas d'internet » behind it),
  platform state left unknown so the first sync writes the new state;
- TV and phones: planning and timer kept (one equipment per phone, each with its own timer);
- the Switch's MACs (nintendo_macs, several) grouped in one equipment.
History (actions, events, presence, extra_grants) is not touched; neither are the old
settings keys, so 0.20 still finds its state after a rollback. Everything (equipment, marker
MARK, legacy map, journal line) is written in one transaction: an interrupted start leaves
the database as 0.20 left it, and the migration runs again; once done it never runs twice.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

MARK = "equipment_schema"          # settings key: "1" once migrated
LEGACY = "equipment_legacy"        # settings key: {"switch"|"ps4"|"tv"|"phone": equipment id}, for old grants


def _macs(raw: str | None, fallback: Iterable[str]) -> list[str]:
    if raw is None:
        return sorted({m.lower() for m in fallback})
    return sorted({m.strip().lower() for m in raw.split(",") if m.strip()})


def _load(raw: str | None) -> dict[str, Any]:
    try:
        v = json.loads(raw) if raw else None
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def migrate_to_equipment(store, nintendo_macs: Iterable[str] = (), ps4_macs: Iterable[str] = (),
                         tz: str = "Europe/Paris", now: float | None = None) -> list[str]:
    """Creates the equipment from the 0.20 settings. Returns one line per created equipment
    (empty when already migrated). `nintendo_macs` / `ps4_macs`: environment values, used when
    the page never saved any (same rule as 0.20)."""
    s = store.settings()
    if s.get(MARK):
        return []
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, ZoneInfo(tz)).date().isoformat()
    open_id, closed_id = store.parents_id(), store.closed_id()
    profiles = {p.id for p in store.profiles()}
    assign = store.assignments()
    hosts = {h["mac"]: h for h in store.hosts()}
    used: set[str] = set()
    names: set[str] = set()
    created: list[str] = []

    def unique(name: str) -> str:
        name = (name.strip() or "Équipement")[:30]          # the page takes 1 to 30 characters
        base, n = name, 2
        while name in names:
            name = f"{base[:26]} ({n})"
            n += 1
        names.add(name)
        return name

    items: list[dict[str, Any]] = []

    def make(name: str, platform: str, profile_id: int | None, macs: list[str], timer: float | None,
             state: str | None, state_ts: float | None, legacy_key: str | None = None) -> dict[str, Any]:
        macs = [m for m in macs if m not in used]
        used.update(macs)
        pid = profile_id if profile_id in profiles else closed_id
        item = {"name": unique(name), "platform": platform, "profile_id": pid, "macs": macs,
                "timer_until": timer if timer and timer > now else None,
                "platform_state": state, "platform_ts": state_ts if state else None, "legacy": legacy_key}
        items.append(item)
        created.append(f"{item['name']} ({platform}, {len(macs)} MAC, planning {pid}"
                       + (f", minuteur jusqu'à {datetime.fromtimestamp(timer, ZoneInfo(tz)):%H:%M}"
                          if item["timer_until"] else "") + ")")
        return item

    def console(mode: dict[str, Any], grant_label: str) -> tuple[int, float | None, str | None]:
        """(planning, timer end, platform state written) for a 0.20 console mode."""
        m = mode.get("mode")
        same_day = mode.get("day") == today
        ts = float(mode.get("ts") or 0)
        if m == "unlocked":
            bonus = mode.get("bonus_min")       # PS4 « +N » on top of « Débloquée »
            return open_id, (ts + int(bonus) * 60 if bonus and same_day else None), "allowed"
        if m == "extra":
            timer = None
            if same_day and mode.get("bonus_min"):                        # PS4: minutes in the mode
                timer = ts + int(mode["bonus_min"]) * 60
            elif same_day:                                                # Switch: the matching grant
                g = [x for x in store.grants_since(ts - 120)
                     if x["console"] == grant_label and x["ts"] <= ts + 120]
                if g:
                    timer = g[0]["ts"] + int(g[0]["minutes"]) * 60
            # state left unknown: written again at the first sync (no limit while the timer runs,
            # instead of the 0.20 « played + N » limit; blocked if the +N is over)
            return closed_id, timer, None
        if m == "blocked":
            return closed_id, None, "blocked"
        return closed_id, None, None             # no choice yet: « Pas d'internet », state unknown

    # Nintendo Switch: its MACs grouped, mode -> planning
    nmacs = _macs(s.get("nintendo_macs"), nintendo_macs)
    nmode = _load(s.get("console_mode"))
    if nmacs or nmode or s.get("nintendo_session_token"):
        pid, timer, state = console(nmode, "switch")
        make("Nintendo Switch", "nintendo", pid, nmacs, timer, state, nmode.get("ts"), "switch")

    # PS4: same, its Wi-Fi stays open (exception kept)
    pmacs = _macs(s.get("ps4_macs"), ps4_macs)
    pmode = _load(s.get("ps4_mode"))
    if pmacs or pmode or s.get("ps4_psn_member"):
        pid, timer, state = console(pmode, "ps4")
        make("PlayStation 4", "ps4", pid, pmacs, timer, state, pmode.get("ts"), "ps4")

    # TV: its planning and its timer
    tmacs = _macs(s.get("tv_macs"), ())
    if tmacs:
        raw_pid = s.get("tv_profile_id")
        pid = int(raw_pid) if raw_pid else assign.get(tmacs[0], closed_id)
        until = _load(s.get("tv_extra")).get("until")
        make("TV", "none", pid, tmacs, float(until) if until else None, None, None, "tv")

    # Phones: one equipment each (own planning, own timer)
    phones = [m for m in _macs(s.get("phone_macs"), ()) if m not in used]
    extras = {k.lower(): v for k, v in _load(s.get("phone_extra")).items()}
    phone_items: dict[str, dict[str, Any]] = {}             # name used by 0.20 in its journal -> item
    for i, mac in enumerate(phones, 1):
        h = hosts.get(mac) or {}
        name = h.get("nickname") or h.get("hostname") or f"Téléphone {i}"
        until = extras.get(mac)
        item = make(name, "none", assign.get(mac, closed_id), [mac], float(until) if until else None,
                    None, None, "phone" if len(phones) == 1 else None)
        for k in (h.get("nickname"), h.get("hostname"), mac):    # 0.20 wrote « téléphone <name> : +N min »
            if k:
                phone_items.setdefault(k, item)

    # « +N » of the 0.20 phones: no MAC in extra_grants; matched with the journal line written
    # at the same time (« téléphone <name> : +N min, ... »), so the Temps view keeps them per phone.
    phone_grants: list[tuple[float, dict[str, Any]]] = []
    if len(phones) > 1:
        events = [e for e in store.events(10_000) if e["source"] == "phone" and e["message"].startswith("téléphone ")]
        for g in store.grants_since(0):
            if g["console"] != "phone":
                continue
            for e in events:
                tag = f" : +{g['minutes']} min"
                if abs(e["ts"] - g["ts"]) <= 2 and tag in e["message"]:
                    item = phone_items.get(e["message"][len("téléphone "):e["message"].index(tag)])
                    if item:
                        phone_grants.append((g["ts"], item))
                    break

    store.migrate_equipment(items, phone_grants, {MARK: "1"}, LEGACY,
                            f"migration 0.21 : {len(created)} équipement(s) créé(s)"
                            + (" : " + " ; ".join(created) if created else ""))
    return created
