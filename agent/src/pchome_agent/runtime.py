"""Settings editable from the page, saved in the database, applied without restart.

A value saved from the page overrides the environment (.env of the stack); the environment
stays the starting value. Secrets (box password, Nintendo token) are never sent back to the page.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import re
import threading
import time
from datetime import datetime
from typing import Any

from .bbox.client import BboxClient
from .enforcer import MODES
from .equipment import (DRIVEN, EVENT_SOURCE, EXTRA_CHOICES, PHASE2_PLATFORMS, PLATFORM_LABEL, PLATFORMS,
                        Decision, decide, new_timer, state_word)
from .store.migrate import migrate_to_equipment

log = logging.getLogger(__name__)

MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
SECRETS = ("bbox_password", "nintendo_session_token", "ps4_psn_tokens")
NINTENDO_FRESH_S = 300        # older Nintendo data: state unknown, nothing written to Nintendo
PS4_FRESH_S = 1800            # PSN is read every 15 min: older than two rounds = state unknown
# Internet stays open while a console command waits for the console (Nintendo applies a change
# only once the console fetched it; seen on 2026-11-14: a +30 min accepted by Nintendo stayed
# pending while the box kept the console cut). The service tracks the command (and gives up
# after 10 min); this short grace only covers the few seconds before it is registered.
SEND_GRACE_S = 30
SYNC_S = 30                   # platform sync pace (and at once after a change from the page)
REASSERT_S = 900              # « blocked » written again at most every 15 min when the platform reads otherwise
RETRY_S = 300                 # a platform write refused: tried again after 5 min, then 15 min, then every hour
RETRY_STEPS_S = (RETRY_S, 900, 3600)
PS4_TIGHT_S = 300             # PS4 timer ending within 5 min: one fresh PSN reading asked (at most every 2 min)
PS4_TIGHT_AGE_S = 120
QUANTUM_MIN = 15              # Sony counts daily limits by quarters of an hour


def _ceil_quarter(minutes: float) -> int:
    q = QUANTUM_MIN
    return int(-(-minutes // q) * q)


def dur_hm(minutes: int) -> str:
    h, m = divmod(int(minutes), 60)
    return f"{h} h {m:02d}" if h and m else f"{h} h" if h else f"{m} min"


def parse_macs(value: Any) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list) or not all(isinstance(m, str) for m in value):
        raise ValueError("liste d'adresses MAC attendue")
    macs = sorted({m.strip().lower() for m in value if m.strip()})
    bad = [m for m in macs if not MAC_RE.match(m)]
    if bad:
        raise ValueError(f"adresse MAC invalide : {', '.join(bad)}")
    return macs


class Runtime:
    def __init__(self, cfg, store, client: BboxClient, ctx, enforcer, nintendo, ps4=None) -> None:
        self.cfg, self.store, self.client, self.ctx = cfg, store, client, ctx
        self.enforcer, self.nintendo, self.ps4 = enforcer, nintendo, ps4
        self._env = {
            "bbox_ip": cfg.bbox_ip or "",
            "enforce": cfg.enforce,
            "protected_macs": ",".join(sorted(cfg.protected_macs)),
            "nintendo_session_token": cfg.nintendo_session_token or "",
            "nintendo_device_id": cfg.nintendo_device_id or "",
        }
        self._grace_until = 0.0
        self._lock = threading.Lock()
        # equipment id -> refused platform write: {"ts", "msg", "count", "want"} (growing retry delay)
        self._fail: dict[int, dict[str, Any]] = {}
        self._dry: dict[int, str] = {}                    # ENFORCE=dry: last state journaled as « would write »
        # equipment id -> generation, bumped (under _lock) by every change of its timer or planning:
        # a platform write is recorded only if the equipment did not change while it was sent
        self._gen: dict[int, int] = {}
        self._refresh_ts = 0.0                            # last fresh PSN reading asked by the sync
        self._stop = threading.Event()
        self._wake = threading.Event()
        ctx.override = enforcer.override = self.equipment_rule
        ctx.override_until = self.equipment_until
        ctx.equipment_profile = self.equipment_profile
        if nintendo is not None:
            nintendo.on_event = lambda level, msg: store.record_event("switch", level, msg)
        if ps4 is not None:                       # PSN token + chosen child survive restarts
            ps4.tokens_get = self.ps4_tokens
            ps4.tokens_set = self.save_ps4_tokens
            ps4.member_get = self.ps4_member
            ps4.member_set = self.save_ps4_member
            ps4.on_event = lambda level, msg: store.record_event("ps4", level, msg)

    # -- reading -------------------------------------------------------------
    def _get(self, key: str) -> tuple[str, str]:
        """(value, source) with source 'page' or 'env'."""
        saved = self.store.settings()
        if key in saved:
            return saved[key], "page"
        if key == "bbox_password":
            try:
                return self.cfg.bbox_password(), "env"
            except (OSError, ValueError):
                return "", "env"
        return self._env.get(key, ""), "env"

    def get(self, key: str) -> str:
        return self._get(key)[0]

    def bbox_password(self) -> str:
        pw = self.get("bbox_password")
        if not pw:
            raise ValueError("mot de passe de la box non renseigné (onglet Réglages)")
        return pw

    def _platform_macs(self, platform: str) -> frozenset[str]:
        return frozenset(m for e in self.store.equipments() if e["platform"] == platform for m in e["macs"])

    @property
    def nintendo_macs(self) -> frozenset[str]:
        return self._platform_macs("nintendo")

    @property
    def ps4_macs(self) -> frozenset[str]:
        return self._platform_macs("ps4")

    # -- secrets and PSN account (database) -----------------------------------
    def ps4_tokens(self) -> dict | None:
        raw = self.store.settings().get("ps4_psn_tokens")
        return json.loads(raw) if raw else None

    def save_ps4_tokens(self, tokens: dict | None) -> None:
        self.store.set_settings({"ps4_psn_tokens": json.dumps(tokens) if tokens else ""})

    def ps4_member(self) -> dict | None:
        raw = self.store.settings().get("ps4_psn_member")
        return json.loads(raw) if raw else None

    def save_ps4_member(self, member: dict | None) -> None:
        self.store.set_settings({"ps4_psn_member": json.dumps(member) if member else ""})

    # -- Nintendo: Internet open while a command waits for the console --------
    def console_changing(self) -> None:
        """Called before sending a change to Nintendo: opens the console's Internet so it can fetch it."""
        self._grace_until = time.time() + SEND_GRACE_S
        poke = getattr(self.enforcer, "poke", None)
        if poke:
            poke()

    def _waiting_sync(self) -> bool:
        n = self.nintendo
        if n is not None and n.configured and n.waiting:
            return True
        return time.time() < self._grace_until

    # -- equipment: one rule (timer OR planning) for the box and the platform --
    def _hhmm(self, ts: float) -> str:
        return datetime.fromtimestamp(ts, getattr(self.ctx, "tz", None)).strftime("%H:%M")

    def _by_mac(self) -> dict[str, dict[str, Any]]:
        return {m: e for e in self.store.equipments() for m in e["macs"]}

    def _src(self, eq: dict[str, Any]) -> str:
        return EVENT_SOURCE.get(eq["platform"], "equipment")

    def _profile(self, eq: dict[str, Any]):
        p = self.store.profile(eq["profile_id"]) if eq.get("profile_id") is not None else None
        return p or self.store.profile(self.store.closed_id())

    def _poke(self) -> None:
        """Apply a change now: platform sync and box enforcer."""
        self._wake.set()
        poke = getattr(self.enforcer, "poke", None)
        if poke:
            poke()

    def _decide(self, eq: dict[str, Any], now: float | None = None) -> Decision:
        """allowed = timer running OR planning open. A timer that is over is cleared (journaled once)."""
        now = time.time() if now is None else now
        until = eq.get("timer_until")
        if until and until <= now:
            with self._lock:
                cur = self.store.equipment(eq["id"])
                if cur and cur["timer_until"] == until:
                    # platform state forced unknown: rewritten for the planning (clears a PS4 override)
                    self.store.set_equipment(eq["id"], timer_until=None, platform_state=None)
                    self._gen[eq["id"]] = self._gen.get(eq["id"], 0) + 1
                    self.store.record_event(self._src(eq), "info",
                                            f"{eq['name']} : fin du temps additionnel, retour au planning")
                    self._wake.set()
            until = None
        return decide(self._profile(eq), until, now, getattr(self.ctx, "tz", None))

    def equipment_rule(self, mac: str) -> tuple[bool, str] | None:
        """(allowed, reason) for a network device of an equipment, or None (not an equipment:
        its own planning applies). The PS4's Internet is never cut (Sony's block needs it online);
        a Switch waiting for a Nintendo command stays online until it has fetched it."""
        eq = self._by_mac().get(mac)
        if eq is None:
            return None
        if eq["platform"] == "ps4":
            return True, f"{eq['name']} : PS4, Internet toujours ouvert (contrôle Sony)"
        if eq["platform"] == "nintendo" and self._waiting_sync():
            return True, f"{eq['name']} : en attente de synchronisation avec Nintendo"
        d = self._decide(eq)
        return d.allowed, f"{eq['name']} : {d.reason}"

    def equipment_until(self, mac: str) -> float | None:
        """Next change of a device of an equipment (end of the timer or of the planning range)."""
        eq = self._by_mac().get(mac)
        if eq is None or eq["platform"] == "ps4" or (eq["platform"] == "nintendo" and self._waiting_sync()):
            return None
        return self._decide(eq).until

    def equipment_profile(self, mac: str) -> int | None:
        """Planning of the equipment of this device (it replaces the device's own), or None."""
        eq = self._by_mac().get(mac)
        if eq is None:
            return None
        return eq["profile_id"] if eq["profile_id"] is not None else self.store.closed_id()

    def platform_view(self, platform: str) -> dict[str, Any]:
        """What the agent knows of a platform: configured, healthy (fresh reading, no error),
        state read (allowed | blocked | limited | None = unknown), error to show on the card."""
        now = time.time()
        if platform == "nintendo":
            n = self.nintendo
            if n is None:
                return {"configured": False, "healthy": False, "error": "module Nintendo absent de cette image"}
            if not n.configured:
                return {"configured": False, "healthy": False,
                        "error": "compte Nintendo non connecté (Réglages → Switch)"}
            st = n.status()
            c, ok, err = st.get("console"), st.get("last_ok_ts"), st.get("last_error")
            fresh = bool(c and ok and now - ok <= NINTENDO_FRESH_S)
            lim = c.get("limit_min") if c else None
            read = None if not fresh else "allowed" if lim is None else "blocked" if lim == 0 else "limited"
            return {"configured": True, "healthy": fresh and not err, "read": read, "read_ts": ok,
                    "error": err or ("état Nintendo périmé" if c and not fresh else None),
                    "waiting": bool(n.waiting), "command": st.get("command"),
                    "name": c.get("name") if c else None, "played_min": c.get("played_min") if c else None,
                    "limit_min": lim}
        if platform == "ps4":
            p = self.ps4
            if p is None:
                return {"configured": False, "healthy": False, "error": "module PS4 absent de cette image"}
            if not p.configured:
                return {"configured": False, "healthy": False,
                        "error": "PSN non connecté ou compte enfant non choisi (Réglages → PS4)"}
            st = getattr(p, "peek", p.status)()          # no fresh PSN reading asked (only the page does)
            ch = st.get("child") or {}
            ok, err, need = st.get("last_ok_ts"), st.get("last_error"), st.get("needs_reconnect")
            fresh = bool(ok and now - ok <= PS4_FRESH_S)
            lim = ch.get("limit_min")
            read = None if not fresh or lim is None else "blocked" if lim == 0 else "allowed"
            # « never write when the state read is unknown » (UNIFICATION.md): a reading without limit is unknown
            return {"configured": True, "healthy": fresh and not err and not need and read is not None,
                    "read": read, "read_ts": ok,
                    "error": ("session PSN à reconnecter" if need else err)
                    or ("état PSN périmé" if ok and not fresh else None)
                    or ("limite PSN illisible" if fresh and lim is None else None),
                    "waiting": bool(getattr(p, "waiting", False)), "command": st.get("command"), "name": ch.get("name"),
                    "played_min": ch.get("used_min"), "limit_min": lim,
                    "playable_until": st.get("playable_until"), "unlock_min": st.get("unlock_min")}
        return {"configured": False, "healthy": False, "error": None}

    def _status(self, eq: dict[str, Any], now: float) -> dict[str, Any]:
        d = self._decide(eq, now)
        p = self._profile(eq)
        out = {k: eq[k] for k in ("id", "name", "platform", "macs", "platform_state", "platform_ts")}
        out.update(platform_label=PLATFORM_LABEL.get(eq["platform"], eq["platform"]),
                   profile_id=p.id, profile_name=p.name, timer_until=d.until if d.by == "timer" else None,
                   allowed=d.allowed, by=d.by, until=d.until, reason=d.reason,
                   wifi_always_open=eq["platform"] == "ps4")
        if eq["platform"] in DRIVEN:
            pv = self.platform_view(eq["platform"])
            fail = self._fail.get(eq["id"])
            if fail and not pv.get("error"):
                pv["error"] = f"écriture refusée : {fail['msg']}"
            out["platform_view"] = pv
        return out

    def equipment_status(self) -> list[dict[str, Any]]:
        now = time.time()
        return [self._status(e, now) for e in self.store.equipments()]

    def _need_equipment(self, eid: Any) -> dict[str, Any]:
        eq = self.store.equipment(eid) if isinstance(eid, int) and not isinstance(eid, bool) else None
        if eq is None:
            raise KeyError(eid)
        return eq

    def _check_profile(self, pid: Any) -> int:
        if pid is None:
            return self.store.closed_id()
        if isinstance(pid, bool) or not isinstance(pid, int):
            raise ValueError("planning : identifiant entier attendu")
        if self.store.profile(pid) is None:
            raise ValueError("planning inconnu")
        return pid

    def save_equipment(self, eid: int, body: dict[str, Any]) -> dict[str, Any]:
        """Create (eid 0) or change an equipment: name, network devices, platform, planning."""
        name = body.get("name")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 30:
            raise ValueError("nom de l'équipement : de 1 à 30 caractères")
        name = name.strip()
        platform = body.get("platform") or "none"
        if platform in PHASE2_PLATFORMS:
            raise ValueError("Family Link : prévu pour une prochaine version")
        if platform not in PLATFORMS:
            raise ValueError(f"plateforme attendue : {', '.join(PLATFORMS)}")
        pid = self._check_profile(body.get("profile_id"))
        macs = parse_macs(body.get("macs", []))
        cur = self._need_equipment(eid) if eid else None
        prot = [m for m in macs if m in self.enforcer.protected]
        if prot:
            raise ValueError(f"appareil protégé, toujours « Pas de restriction » : {', '.join(prot)}")
        known = {h["mac"] for h in self.store.hosts()} | set(cur["macs"] if cur else ())
        unknown = [m for m in macs if m not in known]
        if unknown:
            raise ValueError(f"appareil inconnu de la box : {', '.join(unknown)}")
        if platform in DRIVEN and any(e["platform"] == platform and e["id"] != eid for e in self.store.equipments()):
            raise ValueError(f"un seul équipement {PLATFORM_LABEL[platform]} (une seule console pilotée)")
        with self._lock:
            new_id = self.store.save_equipment(eid or 0, name, platform, pid, macs)
            # saving re-applies: the platform state is written again at the next round
            self.store.set_equipment(new_id, platform_state=None)
            self._gen[new_id] = self._gen.get(new_id, 0) + 1
            self._fail.pop(new_id, None)
        self.store.record_event("agent", "info",
                                f"réglages : équipement « {name} » enregistré ({len(macs)} fiche(s) réseau, "
                                f"plateforme {PLATFORM_LABEL[platform]}, planning « {self.store.profile(pid).name} »)")
        self._poke()
        return self._status(self.store.equipment(new_id), time.time())

    def delete_equipment(self, eid: Any) -> None:
        """The devices go back to their own planning. A console is blocked first when the agent
        may write to it (ENFORCE=on, platform reachable); otherwise it keeps its last state."""
        eq = self._need_equipment(eid)
        if eq["platform"] in DRIVEN and getattr(self.enforcer, "mode", "off") == "on":
            pv = self.platform_view(eq["platform"])
            if pv["configured"] and pv["healthy"] and not pv.get("waiting"):
                self._write(eq, Decision(False, "planning", None, "équipement supprimé"))
        self.store.delete_equipment(eq["id"])
        self._fail.pop(eq["id"], None)
        self.store.record_event("agent", "info", f"réglages : équipement « {eq['name']} » supprimé")
        self._poke()

    def set_equipment_profile(self, eid: Any, profile_id: Any) -> dict[str, Any]:
        eq = self._need_equipment(eid)
        pid = self._check_profile(profile_id)
        with self._lock:                         # every gesture that bumps the generation forgets the state
            self.store.set_equipment(eq["id"], profile_id=pid, platform_state=None)
            self._gen[eq["id"]] = self._gen.get(eq["id"], 0) + 1
            self._fail.pop(eq["id"], None)
        self.store.record_event(self._src(eq), "info",
                                f"{eq['name']} : planning « {self.store.profile(pid).name} »")
        self._poke()
        return self._status(self.store.equipment(eq["id"]), time.time())

    def equipment_add(self, eid: Any, minutes: Any) -> dict[str, Any]:
        """« +N »: allowed N more minutes (clock time, added to the time running, goes on after
        midnight), on every device of the equipment and on its platform; then its planning."""
        if isinstance(minutes, bool) or minutes not in EXTRA_CHOICES:
            raise ValueError(f"minutes attendues : {', '.join(map(str, EXTRA_CHOICES))}")
        self._need_equipment(eid)
        now = time.time()
        with self._lock:                         # no race with the expiry in _decide
            eq = self.store.equipment(eid)
            running = eq["timer_until"] if eq["timer_until"] and eq["timer_until"] > now else None
            until = new_timer(running, now, minutes)
            # platform state forced unknown: a « +N » always opens the platform rights again
            # (PS4 4 h already played, limit changed in the Nintendo app...)
            self.store.set_equipment(eq["id"], timer_until=until, platform_state=None)
            self._gen[eq["id"]] = self._gen.get(eq["id"], 0) + 1
            self._fail.pop(eq["id"], None)          # a « +N » is sent at once, even after a refusal
        self.store.record_grant(f"eq:{eq['id']}", minutes)
        self.store.record_event(self._src(eq), "ok",
                                f"{eq['name']} : +{minutes} min, autorisé jusqu'à {self._hhmm(until)}")
        self._poke()
        return self._status(self.store.equipment(eq["id"]), now)

    def equipment_cancel(self, eid: Any) -> dict[str, Any]:
        """« Revenir au planning » : the timer stops now."""
        self._need_equipment(eid)
        with self._lock:
            eq = self.store.equipment(eid)
            had = bool(eq["timer_until"])
            if had:
                self.store.set_equipment(eq["id"], timer_until=None, platform_state=None)
                self._gen[eq["id"]] = self._gen.get(eq["id"], 0) + 1
                self._fail.pop(eq["id"], None)
        if had:
            self.store.record_event(self._src(eq), "info", f"{eq['name']} : temps additionnel annulé, retour au planning")
            self._poke()
        return self._status(self.store.equipment(eq["id"]), time.time())

    # -- platform writes: on state changes, and « blocked » re-asserted -------
    def sync_platforms(self) -> None:
        for eq in self.store.equipments():
            if eq["platform"] in DRIVEN:
                try:
                    self._sync_one(eq)
                except Exception as e:                     # never stop the other equipment
                    log.warning("equipment %s: sync failed: %s", eq["name"], e)

    def _sync_one(self, eq: dict[str, Any]) -> None:
        """Writes the platform only when the wanted state changes (a « +N », its end or « back to
        the planning » force it), re-asserts « blocked » when a fresh reading says otherwise, and
        keeps the platform open for the whole timer (PS4: daily override = played + time left,
        rewritten after midnight; Nintendo: limit at least played + time left). Nothing is written
        while the platform is unknown, stale, in error or busy with a command (the box still
        follows the planning), nor with ENFORCE=off; ENFORCE=dry journals what would be written."""
        pv = self.platform_view(eq["platform"])
        now = time.time()
        eid = eq["id"]
        for _ in range(3):                    # equipment read again, decision and generation consistent
            with self._lock:
                gen = self._gen.get(eid, 0)
                eq = self.store.equipment(eid)
            if eq is None:
                return
            d = self._decide(eq, now)         # may clear an expired timer (generation bumped)
            with self._lock:
                if self._gen.get(eid, 0) == gen:
                    eq = self.store.equipment(eid) or eq
                    break
        else:
            return
        if (eq["platform"] == "ps4" and d.by == "timer" and d.until and d.until - now <= PS4_TIGHT_S
                and pv.get("read_ts") and now - pv["read_ts"] > PS4_TIGHT_AGE_S
                and now - self._refresh_ts > PS4_TIGHT_AGE_S):
            refresh = getattr(self.ps4, "refresh", None)          # timer ending: read Sony a bit closer
            if refresh:
                self._refresh_ts = now                            # at most every 2 min, even if Sony fails
                refresh()
        if not pv["configured"] or not pv["healthy"] or pv.get("waiting"):
            return
        want = state_word(d.allowed)
        fail = self._fail.get(eid)
        if fail:
            if fail["want"] != want:                              # wanted state changed: no more waiting
                self._fail.pop(eid, None)
            elif now - fail["ts"] < RETRY_STEPS_S[min(fail["count"], len(RETRY_STEPS_S)) - 1]:
                return
        last = eq["platform_ts"] or 0
        tz = getattr(self.ctx, "tz", None)
        if want != eq["platform_state"]:
            self._write(eq, d, pv=pv, gen=gen)
        elif (want == "blocked" and pv.get("read") not in (None, "blocked")
              and (pv.get("read_ts") or 0) > last and now - last >= REASSERT_S):
            self._write(eq, d, was=pv["read"], pv=pv, gen=gen)
        elif want == "allowed" and d.by == "timer":
            if (eq["platform"] == "ps4"
                    and datetime.fromtimestamp(last, tz).date() != datetime.fromtimestamp(now, tz).date()):
                self._write(eq, d, pv=pv, gen=gen)                 # Sony's override is per day: after midnight
            elif (eq["platform"] == "nintendo" and pv.get("limit_min") is not None
                  and pv["limit_min"] < (pv.get("played_min") or 0) + (d.until - now) / 60 - 1
                  and (pv.get("read_ts") or 0) > last and now - last >= REASSERT_S):
                self._write(eq, d, was=pv["read"], pv=pv, gen=gen) # limit cut elsewhere during the timer

    def _today_min(self, d: Decision, pv: dict[str, Any] | None) -> int | None:
        """PS4 allowed by the timer: today's limit = played + time left on the timer (quarter of an
        hour above), never below the daily allowance."""
        if d.by != "timer" or not d.allowed or not d.until:
            return None
        unlock = getattr(self.cfg, "ps4_unlock_min", 240)
        played = (pv or {}).get("played_min") or 0
        if (pv or {}).get("read_ts"):          # reading up to 15 min old: the child may have played since
            played += max(0.0, time.time() - pv["read_ts"]) / 60
        return _ceil_quarter(max(unlock, played + (d.until - time.time()) / 60))

    def _write(self, eq: dict[str, Any], d: Decision, was: str | None = None,
               pv: dict[str, Any] | None = None, gen: int | None = None) -> None:
        drv = self.nintendo if eq["platform"] == "nintendo" else self.ps4
        label = PLATFORM_LABEL[eq["platform"]]
        today = self._today_min(d, pv) if eq["platform"] == "ps4" else None
        unlock = getattr(self.cfg, "ps4_unlock_min", 240)
        what = {("nintendo", True): "sans limite", ("nintendo", False): "limite 0",
                ("ps4", True): (f"{dur_hm(today)} aujourd'hui" if today else f"{unlock // 60} h par jour"),
                ("ps4", False): "limite 0, déconnexion forcée"}[(eq["platform"], d.allowed)]
        mode = getattr(self.enforcer, "mode", "off")
        if mode != "on":
            key = f"{d.allowed}/{d.by}/{d.until}"
            if mode == "dry" and self._dry.get(eq["id"]) != key:
                self._dry[eq["id"]] = key
                self.store.record_event(self._src(eq), "info", f"simulation : {eq['name']} : écrirait "
                                        f"{'autorisé' if d.allowed else 'bloqué'} ({d.reason}), {label} : {what}")
            return
        if eq["platform"] == "nintendo":
            self.console_changing()                       # the console must be online to fetch it
        try:
            if today is not None:
                drv.set_allowed(d.allowed, today_min=today)
            else:
                drv.set_allowed(d.allowed)
        except Exception as e:
            msg = str(e) or e.__class__.__name__
            want = state_word(d.allowed)
            with self._lock:
                changed = gen is not None and self._gen.get(eq["id"], 0) != gen
            if changed:                                     # a gesture came during the call: no delay,
                self.store.record_event(self._src(eq), "error",    # its own write goes at the next round
                                        f"{eq['name']} : écriture {label} refusée ({msg})")
                self._wake.set()
                return
            prev = self._fail.get(eq["id"])
            count = prev["count"] + 1 if prev and prev["want"] == want else 1
            self._fail[eq["id"]] = {"ts": time.time(), "msg": msg, "count": count, "want": want}
            if not prev or prev["msg"] != msg:              # one journal line per error, not per retry
                delay = RETRY_STEPS_S[min(count, len(RETRY_STEPS_S)) - 1]
                self.store.record_event(self._src(eq), "error", f"{eq['name']} : écriture {label} refusée ({msg}), "
                                                               f"nouvel essai dans {delay // 60} min, puis "
                                                               f"toutes les {RETRY_STEPS_S[-1] // 60} min au plus")
            return
        self._fail.pop(eq["id"], None)
        self._dry.pop(eq["id"], None)
        with self._lock:
            if gen is not None and self._gen.get(eq["id"], 0) != gen:
                # a gesture (« +N », back to the planning, planning, save) came during the call: the
                # value just sent may be outdated, so the state is unknown and written at the next round
                self.store.set_equipment(eq["id"], platform_state=None)
                self._wake.set()
                return
            self.store.set_equipment(eq["id"], platform_state=state_word(d.allowed), platform_ts=time.time())
        if was is not None:
            self.store.record_event(self._src(eq), "info",
                                    f"{eq['name']} : ré-application : {'blocage' if not d.allowed else 'ouverture'} "
                                    f"rétabli{'e' if d.allowed else ''} (état lu : {was})")
            return
        self.store.record_event(self._src(eq), "ok",
                                f"{eq['name']} : {'autorisé' if d.allowed else 'bloqué'} ({d.reason}), "
                                f"{label} : {what}")

    def run_sync(self) -> None:
        """Thread: platform sync every SYNC_S, and at once after a change (poke)."""
        while not self._stop.is_set():
            self._wake.clear()                   # before the round: a poke during it is not lost
            try:
                self.sync_platforms()
            except Exception as e:
                log.warning("platform sync failed: %s", e)
            self._wake.wait(SYNC_S)

    def stop_sync(self) -> None:
        self._stop.set()
        self._wake.set()

    # -- start ---------------------------------------------------------------
    def apply_all(self) -> None:
        """At start: migrates the 0.20 settings once, then pushes the effective settings into the running parts."""
        created = migrate_to_equipment(self.store, self.cfg.nintendo_macs, self.cfg.ps4_macs,
                                       tz=getattr(self.cfg, "timezone", "Europe/Paris"))
        if created:
            log.info("migration 0.21: %d equipment created", len(created))
        self.client.reconfigure(self.bbox_password, self.get("bbox_ip") or None)
        self._apply_enforce(self.get("enforce"))
        self._apply_protected(parse_macs(self.get("protected_macs")))
        self._apply_nintendo()
        self._apply_ps4()

    def _apply_enforce(self, mode: str) -> None:
        self.enforcer.mode = mode if mode in MODES else "off"

    def _apply_protected(self, macs: list[str]) -> None:
        self.ctx.protected = self.enforcer.protected = frozenset(macs)

    def _apply_nintendo(self) -> None:
        if self.nintendo is not None:
            self.nintendo.apply(self.get("nintendo_session_token") or None,
                                self.get("nintendo_device_id") or None)

    def _apply_ps4(self) -> None:
        if self.ps4 is not None:
            self.ps4.apply()

    # -- page ----------------------------------------------------------------
    def public(self) -> dict[str, Any]:
        def src(k):
            return self._get(k)[1]
        consoles = self.store.settings().get("nintendo_consoles")
        return {
            "box": {"ip": self.get("bbox_ip"), "ip_source": src("bbox_ip"),
                    "password_set": bool(self._get("bbox_password")[0]), "password_source": src("bbox_password")},
            "enforce": {"mode": self.get("enforce"), "source": src("enforce"), "modes": list(MODES)},
            "protected": {"macs": parse_macs(self.get("protected_macs")), "source": src("protected_macs")},
            "nintendo": {"connected": bool(self.get("nintendo_session_token")),
                         "source": src("nintendo_session_token"),
                         "macs": sorted(self.nintendo_macs), "device_id": self.get("nintendo_device_id") or None,
                         "consoles": json.loads(consoles) if consoles else [],
                         "available": self.nintendo is not None},
            "ps4": {"connected": bool(self.ps4_tokens()),
                    "member": self.ps4_member(),
                    "macs": sorted(self.ps4_macs),
                    "unlock_min": self.cfg.ps4_unlock_min,
                    "status": self.ps4.status() if self.ps4 is not None else None,
                    "available": self.ps4 is not None},
            "equipment": self.equipment_status(),
            "platforms": [{"id": p, "label": PLATFORM_LABEL[p]} for p in PLATFORMS],
            "extra_choices": list(EXTRA_CHOICES),
        }

    def update_box(self, ip: Any, password: Any) -> None:
        """Checks the login with the new values before saving them. Empty password = keep."""
        if not isinstance(ip, str) or not isinstance(password, (str, type(None))):
            raise ValueError("adresse IP et mot de passe : texte attendu")
        ip = ip.strip()
        if ip:
            try:
                ipaddress.IPv4Address(ip)
            except ValueError:
                raise ValueError(f"adresse IPv4 invalide : {ip}") from None
        new_pw = password or self.get("bbox_password")
        if not new_pw:
            raise ValueError("mot de passe de la box obligatoire")
        probe = BboxClient(self.cfg.bbox_url, lambda: new_pw, connect_ip=ip or None)
        probe.check_login()                       # BboxError if refused or unreachable
        values: dict[str, str | None] = {"bbox_ip": ip}
        if password:
            values["bbox_password"] = password
        self.store.set_settings(values)
        self.client.reconfigure(self.bbox_password, ip or None)
        log.info("settings: box updated from the page (ip %s, password %s)", ip or "by name",
                 "changed" if password else "kept")
        self.store.record_event("agent", "ok", f"réglages : box enregistrée (adresse {ip or 'par le nom'}, "
                                              f"mot de passe {'changé' if password else 'inchangé'}, connexion testée)")

    def update_enforce(self, mode: Any) -> None:
        if mode not in MODES:
            raise ValueError(f"mode attendu : {', '.join(MODES)}")
        self.store.set_settings({"enforce": mode})
        self._apply_enforce(mode)
        log.info("settings: enforcement mode %s", mode)
        self.store.record_event("agent", "info", "réglages : application des plannings "
                                + {"off": "arrêtée", "dry": "en simulation", "on": "active"}[mode])

    def update_protected(self, macs: Any) -> None:
        macs = parse_macs(macs)
        self.store.set_settings({"protected_macs": ",".join(macs)})
        self._apply_protected(macs)
        log.info("settings: %d protected device(s)", len(macs))
        self.store.record_event("agent", "info", f"réglages : {len(macs)} appareil(s) protégé(s)")

    def _reset_platform_state(self, platform: str) -> None:
        """Another console or child account: its state is unknown, written again at the next sync."""
        for e in self.store.equipments():
            if e["platform"] == platform:
                self.store.set_equipment(e["id"], platform_state=None, platform_ts=None)

    def update_nintendo(self, device_id: Any) -> None:
        """Which console of the Nintendo account is controlled (only with several consoles)."""
        if device_id is not None and not isinstance(device_id, str):
            raise ValueError("identifiant de console : texte attendu")
        old_id = self.get("nintendo_device_id") or None
        self.store.set_settings({"nintendo_device_id": (device_id or "").strip()})
        if (device_id or None) != old_id:
            self._apply_nintendo()
            self._reset_platform_state("nintendo")
        self.store.record_event("agent", "info", "réglages : console Nintendo choisie")

    def ps4_connect(self, npsso: Any) -> dict:
        """Connect to PSN with a one-time npsso (Family Manager account): saves the token and
        returns the family's child accounts; auto-selects the only child if there is just one."""
        if self.ps4 is None:
            raise ValueError("module PS4 absent de cette image")
        if not isinstance(npsso, str) or not npsso.strip():
            raise ValueError("npsso attendu")
        children = self.ps4.list_children(npsso.strip())      # authenticates + saves the token
        self.store.record_event("ps4", "ok", f"réglages : PSN connecté, {len(children)} compte(s) enfant")
        if len(children) == 1:
            self._select_member(children[0])
        return {"children": children, "member": self.ps4_member()}

    def ps4_select(self, member_id: Any) -> dict:
        """Choose which child account the PS4 card controls."""
        if self.ps4 is None:
            raise ValueError("module PS4 absent de cette image")
        if not isinstance(member_id, str) or not member_id:
            raise ValueError("identifiant de compte attendu")
        children = self.ps4.list_children()                   # from the saved token
        chosen = next((k for k in children if k["member_id"] == member_id), None)
        if chosen is None:
            raise ValueError("compte enfant inconnu dans la famille")
        self._select_member(chosen)
        return {"children": children, "member": self.ps4_member()}

    def _select_member(self, child: dict) -> None:
        prev = self.ps4_member() or {}
        self.save_ps4_member(child)
        if prev.get("member_id") != child.get("member_id"):
            self._reset_platform_state("ps4")                 # another child: state written again
        self._apply_ps4()
        self.store.record_event("ps4", "info", f"réglages : compte PS4 = {child.get('name')}")

    def ps4_logout(self) -> None:
        # keep the equipment; drop the PSN token and the chosen child
        self.store.set_settings({"ps4_psn_tokens": "", "ps4_psn_member": ""})
        self._reset_platform_state("ps4")
        self._apply_ps4()
        log.info("settings: PS4 PSN disconnected")
        self.store.record_event("ps4", "info", "réglages : PSN déconnecté")

    def nintendo_login_finish(self, url: Any) -> list[dict[str, str]]:
        if self.nintendo is None:
            raise ValueError("module Nintendo absent de cette image")
        if not isinstance(url, str):
            raise ValueError("lien npf attendu")
        token, consoles = self.nintendo.login_finish(url)
        values = {"nintendo_session_token": token, "nintendo_consoles": json.dumps(consoles, ensure_ascii=False)}
        if len(consoles) == 1:
            values["nintendo_device_id"] = consoles[0]["id"]
        self.store.set_settings(values)
        self._apply_nintendo()
        self._reset_platform_state("nintendo")
        log.info("settings: Nintendo account connected (%d console(s))", len(consoles))
        self.store.record_event("agent", "ok", f"réglages : compte Nintendo connecté ({len(consoles)} console(s))")
        return consoles

    def nintendo_logout(self) -> None:
        self.store.set_settings({"nintendo_session_token": "", "nintendo_consoles": None, "nintendo_device_id": ""})
        self._apply_nintendo()
        log.info("settings: Nintendo account disconnected")
        self.store.record_event("agent", "info", "réglages : compte Nintendo déconnecté")
