"""Applies the profiles to the box. The agent is the only source of truth.

Every `tick_s` (30 s) it computes the wanted state of each device and writes the
devices whose box state differs. Every `full_s` (60 s) it rewrites every managed
and protected device, even if nothing seems to differ, so a change made in the
box app (e.g. from a parent's phone) is undone within a minute.

Box model (checked on 2026-11-13): the box planning is set once to "cut all day",
so `parentalcontrol.enable = 1` means cut and `0` means free.

Guards:
- protected devices are always written free, never cut (also refused by `plan`);
- every device has a profile: without an explicit choice it is « Pas d'internet »
  (no Internet), so a new or unknown device is cut until a parent picks a profile;
- a game console linked to its Nintendo account follows the console instead of its profile:
  Internet open while the console may be played (unlocked, or play time left today), cut
  otherwise; the profile applies again when the Nintendo state is unknown or stale;
- nothing is written unless the box planning really is "cut all day";
- modes: off (compute only), dry (log what would be written), on (write).
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable

from .profiles import Profile, is_allowed

log = logging.getLogger(__name__)

MODES = ("off", "dry", "on")


@dataclass(frozen=True)
class Action:
    mac: str
    enable: bool      # True = cut
    reason: str


# override(mac) -> (allowed, reason) to replace the profile, or None to keep it
Override = Callable[[str], "tuple[bool, str] | None"]


def plan(box_hosts: Iterable[dict[str, Any]], profiles: dict[int, Profile], assign: dict[str, int],
         open_id: int, closed_id: int, protected: frozenset[str], now: datetime, full: bool,
         override: Override | None = None) -> list[Action]:
    """Pure: which writes to send. box_hosts: dicts with mac, parental_enable.
    Every device has a profile: protected -> « Pas de restriction », explicit choice, else « Pas d'internet »."""
    out: list[Action] = []
    for h in box_hosts:
        mac = h["mac"]
        if not mac:
            continue
        current = bool(h["parental_enable"])
        rule = None if mac in protected or override is None else override(mac)
        if rule is not None:
            allowed, reason = rule
            want = not allowed
        else:
            if mac in protected:
                p, reason = profiles[open_id], "appareil protégé"
            elif mac in assign and assign[mac] in profiles:
                p = profiles[assign[mac]]
                reason = f"planning {p.name}"
            else:
                p, reason = profiles[closed_id], f"{profiles[closed_id].name} (par défaut)"
            want = not is_allowed(p, now)
        reason += " : coupé" if want else " : libre"
        if want != current:
            out.append(Action(mac, want, reason + " (écart corrigé)"))
        elif full:
            out.append(Action(mac, want, reason + " (réécriture)"))
    return out


def scheduler_is_cut_all_day(sched: dict[str, Any]) -> bool:
    """True when the box planning is active and one enabled saved rule covers 00:00-24:00 every day."""
    if not sched.get("enable"):
        return False
    for r in sched.get("savedRules") or []:
        days = {d.strip() for d in str(r.get("occurency", "")).split(",") if d.strip()}
        if r.get("enable") and r.get("intervals") == "00:00,24:00" and days == {"0", "1", "2", "3", "4", "5", "6"}:
            return True
    return False


class Enforcer:
    def __init__(self, client, store, protected: frozenset[str], now: Callable[[], datetime],
                 mode: str = "off", tick_s: float = 30, full_s: float = 60, sched_check_s: float = 300) -> None:
        if mode not in MODES:
            raise ValueError(f"ENFORCE must be one of {MODES}")
        self.client, self.store = client, store
        self.protected = frozenset(m.lower() for m in protected)
        self.now = now
        self.mode = mode
        self.tick_s, self.full_s, self.sched_check_s = tick_s, full_s, sched_check_s
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.override: Override | None = None
        self._last_full = 0.0
        self._last_sched = 0.0
        self.scheduler_ok: bool | None = None
        self.last_error: str | None = None
        self.last_run: float | None = None

    def status(self) -> dict[str, Any]:
        return {"mode": self.mode, "scheduler_ok": self.scheduler_ok, "last_run": self.last_run,
                "last_error": self.last_error}

    def check_scheduler(self) -> None:
        self.scheduler_ok = scheduler_is_cut_all_day(self.client.scheduler())
        self._last_sched = time.monotonic()
        if not self.scheduler_ok:
            log.error("box planning is not 'cut all day': no write until it is")

    def run_once(self) -> list[Action]:
        if self.mode == "off":
            return []
        if self.scheduler_ok is None or time.monotonic() - self._last_sched >= self.sched_check_s:
            self.check_scheduler()
        if not self.scheduler_ok:
            self.last_error = "planning de la box différent de « tout coupé » : aucune écriture"
            return []
        full = time.monotonic() - self._last_full >= self.full_s
        profiles = {p.id: p for p in self.store.profiles()}
        actions = plan(self.store.hosts(), profiles, self.store.assignments(), self.store.parents_id(),
                       self.store.closed_id(), self.protected, self.now(), full, override=self.override)
        ts = time.time()
        errors = []
        for a in actions:
            if a.enable and a.mac in self.protected:      # belt and braces
                errors.append(f"refusé : couper un appareil protégé ({a.mac})")
                continue
            if self.mode == "dry":
                self.store.record_action(ts, a.mac, a.enable, a.reason, "simulation")
                continue
            try:
                self.client.set_host_control(a.mac, a.enable)
                self.store.record_action(ts, a.mac, a.enable, a.reason, "ok")
                self.store.set_box_control(a.mac, a.enable)
            except Exception as e:                        # keep going for the other devices
                errors.append(f"{a.mac}: {e}")
                self.store.record_action(ts, a.mac, a.enable, a.reason, f"échec : {e}")
        if full:
            self._last_full = time.monotonic()
        self.last_run = ts
        self.last_error = "; ".join(errors) or None
        return actions

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as e:
                self.last_error = str(e)
                log.warning("enforcer failed: %s", e)
            self._wake.wait(self.tick_s)
            self._wake.clear()

    def poke(self) -> None:
        """Run now instead of at the next tick (after a console change)."""
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
