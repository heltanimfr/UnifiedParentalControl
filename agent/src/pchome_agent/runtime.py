"""Settings editable from the page, saved in the database, applied without restart.

A value saved from the page overrides the environment (.env of the stack); the environment
stays the starting value. Secrets (box password, Nintendo token, PSN tokens, Family Link service
key) are never sent back to the page.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import re
import threading
import time
import urllib.parse
from datetime import datetime
from typing import Any

from .bbox.client import BboxClient
from .enforcer import MODES
from .equipment import (DRIVEN, EVENT_SOURCE, EXTRA_CHOICES, PLATFORM_LABEL, PLATFORMS, READ_ONLY,
                        Decision, decide, fl_state, new_timer, state_word)
from .store.migrate import migrate_to_equipment

log = logging.getLogger(__name__)

MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
SECRETS = ("bbox_password", "nintendo_session_token", "ps4_psn_tokens", "familylink_api_key")
FL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")      # Google ids of a child or of a device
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
# Family Link (0.23): Google answers 200 even for an override that does not take (HAFamilyLink
# #141), so every write is read back, after 3 s then 5 s more if the first reading disagrees.
FL_VERIFY_S = (3, 5)
FL_BONUS_TOL_S = 180          # bonus read back: end within 3 min of the timer's end
FL_OWN_KEY = "familylink_own_overrides"   # bonuses pc-home posted: {device id: [[override id, end ts]]}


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
    def __init__(self, cfg, store, client: BboxClient, ctx, enforcer, nintendo, ps4=None, familylink=None) -> None:
        self.cfg, self.store, self.client, self.ctx = cfg, store, client, ctx
        self.enforcer, self.nintendo, self.ps4, self.familylink = enforcer, nintendo, ps4, familylink
        self._env = {
            "familylink_url": getattr(cfg, "familylink_url", None) or "",
            "familylink_api_key": getattr(cfg, "familylink_api_key", None) or "",
            "familylink_email": "",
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
        self._fl_ext: dict[int, str] = {}                 # Family Link bonus posted elsewhere, journaled once
        self._fl_verify_s = FL_VERIFY_S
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
        if familylink is not None:                # state changes of the reading are journaled
            familylink.on_event = lambda level, msg: store.record_event("familylink", level, msg)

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
        elif eq["platform"] == "familylink":
            out["familylink"] = {"child_id": eq.get("fl_child_id"), "device_id": eq.get("fl_device_id")}
            pv = self.familylink_view(eq)
            fail = self._fail.get(eq["id"])
            if fail and not pv.get("error"):
                pv["error"] = f"écriture refusée : {fail['msg']}"
            pv["wanted"] = {"state": "bonus" if fl_state(d).startswith("bonus@") else
                            "unlocked" if d.allowed else "locked",
                            "until": d.until if d.by == "timer" else None}
            pv["bonus_external"] = self._fl_external(eq, pv, now)
            pv["write_mode"] = getattr(self.enforcer, "mode", "off")
            out["platform_view"] = pv
        return out

    def familylink_view(self, eq: dict[str, Any]) -> dict[str, Any]:
        """Family Link state read for the equipment's device (the writes are made by _sync_fl)."""
        if self.familylink is None:
            return {"configured": False, "healthy": False, "read_only": False,
                    "error": "module Family Link absent de cette image"}
        return self.familylink.device(eq.get("fl_child_id"), eq.get("fl_device_id"))

    def familylink_wanted(self) -> None:
        """The page is open (it reads the equipment): Family Link read again, at most every 2 min."""
        if self.familylink is not None and any(e["platform"] == "familylink" for e in self.store.equipments()):
            self.familylink.wanted()

    def _familylink_ids(self, body: dict[str, Any], eid: int) -> tuple[str, str]:
        child, device = body.get("fl_child_id"), body.get("fl_device_id")
        if not (isinstance(child, str) and FL_ID_RE.match(child) and isinstance(device, str)
                and FL_ID_RE.match(device)):
            raise ValueError("Family Link : choisir l'enfant et l'appareil (Réglages → Family Link d'abord)")
        st = self.familylink.status() if self.familylink is not None else None
        if st and st["children"]:                  # lists read from Google: the choice must be one of them
            kid = next((c for c in st["children"] if c["id"] == child), None)
            if kid is None or not any(d["id"] == device for d in kid["devices"]):
                raise ValueError("Family Link : enfant ou appareil inconnu chez Google")
        if any(e["platform"] == "familylink" and e.get("fl_device_id") == device and e["id"] != eid
               for e in self.store.equipments()):
            raise ValueError("Family Link : cet appareil est déjà dans un autre équipement")
        return child, device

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
        if platform not in PLATFORMS:
            raise ValueError(f"plateforme attendue : {', '.join(PLATFORMS)}")
        pid = self._check_profile(body.get("profile_id"))
        macs = parse_macs(body.get("macs", []))
        cur = self._need_equipment(eid) if eid else None
        fl = self._familylink_ids(body, eid) if platform == "familylink" else (None, None)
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
            new_id = self.store.save_equipment(eid or 0, name, platform, pid, macs, fl)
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
            if eq["platform"] in DRIVEN or eq["platform"] == "familylink":
                try:
                    (self._sync_fl if eq["platform"] == "familylink" else self._sync_one)(eq)
                except Exception as e:                     # never stop the other equipment
                    log.warning("equipment %s: sync failed: %s", eq["name"], e)

    def _consistent(self, eid: int, now: float) -> tuple[Decision, dict[str, Any], int] | None:
        """Equipment read again, decision and generation consistent (or None)."""
        for _ in range(3):
            with self._lock:
                gen = self._gen.get(eid, 0)
                eq = self.store.equipment(eid)
            if eq is None:
                return None
            d = self._decide(eq, now)         # may clear an expired timer (generation bumped)
            with self._lock:
                if self._gen.get(eid, 0) == gen:
                    return d, self.store.equipment(eid) or eq, gen
        return None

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
        got = self._consistent(eid, now)
        if got is None:
            return
        d, eq, gen = got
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
            self._write_failed(eq, label, str(e) or e.__class__.__name__, state_word(d.allowed), gen)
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

    def _write_failed(self, eq: dict[str, Any], label: str, msg: str, want: str, gen: int | None) -> None:
        """A platform write refused: tried again after 5, 15, then 60 min (one journal line per error)."""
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

    # -- Family Link (0.23): lock, unlock, bonus ---------------------------------
    def _fl_own(self) -> dict[str, list]:
        raw = self.store.settings().get(FL_OWN_KEY)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    def _fl_own_set(self, dev: str, items: list) -> None:
        data = self._fl_own()
        now = time.time()
        items = [it for it in items if isinstance(it, list) and len(it) == 2 and it[1] > now - 3600][-20:]
        if items:
            data[dev] = items
        else:
            data.pop(dev, None)
        self.store.set_settings({FL_OWN_KEY: json.dumps(data) if data else None})

    def _fl_own_ids(self, dev: str, now: float) -> list[str]:
        """Bonuses pc-home posted on this device that may still run (Google stacks them: each
        one is cancelled, HAFamilyLink discussion #142)."""
        return [it[0] for it in self._fl_own().get(dev, []) if isinstance(it, list) and len(it) == 2 and it[1] > now]

    def _fl_is_own(self, dev: str, pv: dict[str, Any]) -> bool:
        """The override read was posted by pc-home: its id is one pc-home recorded, or it was
        posted by the signed-in (dedicated) parent account."""
        oid, by = pv.get("override_id"), pv.get("override_by")
        if oid and any(it[0] == oid for it in self._fl_own().get(dev, []) if isinstance(it, list) and it):
            return True
        acc = getattr(self.familylink, "account_id", None)
        return bool(by and acc and by == acc)

    def _fl_external(self, eq: dict[str, Any], pv: dict[str, Any], now: float) -> bool:
        bu = pv.get("bonus_until")
        return bool(bu and bu > now and not self._fl_is_own(eq.get("fl_device_id") or "", pv))

    def _fl_what(self, want: str) -> str:
        if want.startswith("bonus@"):
            return f"bonus jusqu'à {self._hhmm(int(want[6:]))}"
        return "déverrouillé" if want == "allowed" else "verrouillé"

    def _sync_fl(self, eq: dict[str, Any]) -> None:
        """Family Link, same contract as the consoles: written only when the wanted state changes
        (« +N », its end, « back to the planning », planning range, save), « locked » re-asserted at
        most every 15 min when a fresh reading shows the phone unlocked (never over a bonus), a
        pc-home bonus written again once after midnight if Google dropped it. A bonus posted in
        the Family Link app is left alone (journaled once): nothing is written to that phone
        until it is over. Nothing is written while the reading is unknown, stale, expired or in
        error, nor with ENFORCE=off; ENFORCE=dry journals what would be written."""
        if self.familylink is None:
            return
        now = time.time()
        eid = eq["id"]
        got = self._consistent(eid, now)
        if got is None:
            return
        d, eq, gen = got
        pv = self.familylink_view(eq)
        if not pv.get("configured") or not pv.get("healthy") or not eq.get("fl_child_id") or not eq.get("fl_device_id"):
            return
        want = fl_state(d)
        bu = pv.get("bonus_until")
        bonus_on = bool(bu and bu > now)
        if self._fl_external(eq, pv, now):
            key = f"{pv.get('override_id')}/{int(bu)}"
            if self._fl_ext.get(eid) != key:
                self._fl_ext[eid] = key
                self.store.record_event(self._src(eq), "info",
                                        f"{eq['name']} : bonus Family Link posé hors pc-home jusqu'à "
                                        f"{self._hhmm(bu)}, laissé tel quel")
            return
        self._fl_ext.pop(eid, None)
        fail = self._fail.get(eid)
        if fail:
            if fail["want"] != want:                              # wanted state changed: no more waiting
                self._fail.pop(eid, None)
            elif now - fail["ts"] < RETRY_STEPS_S[min(fail["count"], len(RETRY_STEPS_S)) - 1]:
                return
        last = eq["platform_ts"] or 0
        fresh_since = (pv.get("read_ts") or 0) > last
        tz = getattr(self.ctx, "tz", None)
        if want != eq["platform_state"]:
            self._write_fl(eq, d, want, pv, gen)
        elif (want == "blocked" and pv.get("locked") is False and not bonus_on and fresh_since
              and now - last >= REASSERT_S):
            self._write_fl(eq, d, want, pv, gen, was="allowed")
        elif (want.startswith("bonus@") and pv.get("locked") is True and not bonus_on and fresh_since
              and d.until and d.until - now > 120
              and datetime.fromtimestamp(last, tz).date() != datetime.fromtimestamp(now, tz).date()):
            self._write_fl(eq, d, want, pv, gen, was="minuit")      # bonus dropped at the change of day

    def _write_fl(self, eq: dict[str, Any], d: Decision, want: str, pv: dict[str, Any], gen: int,
                  was: str | None = None) -> None:
        """Cancels the bonuses pc-home posted on the phone, then writes the wanted state (bonus of
        the time left, unlock or lock), then reads it back to confirm."""
        eid, man = eq["id"], self.familylink
        child, dev = eq["fl_child_id"], eq["fl_device_id"]
        what = self._fl_what(want)
        mode = getattr(self.enforcer, "mode", "off")
        if mode != "on":
            if mode == "dry" and self._dry.get(eid) != want:
                self._dry[eid] = want
                self.store.record_event(self._src(eq), "info", f"simulation : {eq['name']} : écrirait "
                                        f"{'autorisé' if d.allowed else 'bloqué'} ({d.reason}), Family Link : {what}")
            return

        def moved() -> bool:
            with self._lock:
                if self._gen.get(eid, 0) == gen:
                    return False
                self.store.set_equipment(eid, platform_state=None)   # written again at the next round
            self._wake.set()
            return True
        try:
            own = set(self._fl_own_ids(dev, time.time()))
            if pv.get("bonus_until") and pv.get("override_id") and self._fl_is_own(dev, pv):
                own.add(pv["override_id"])
            for oid in sorted(own):
                man.cancel(child, oid)
                self._fl_own_set(dev, [it for it in self._fl_own().get(dev, []) if it[0] != oid])
                if moved():
                    return
            if want.startswith("bonus@"):
                secs = int(-(-(d.until - time.time()) // 1))
                if secs < 60:                     # the timer ends within a minute: the planning follows
                    return
                secs = min(secs, 24 * 3600)
                oid = man.write(child, dev, 10, secs)
                if oid:
                    self._fl_own_set(dev, self._fl_own().get(dev, []) + [[oid, time.time() + secs]])
            else:
                man.write(child, dev, 4 if d.allowed else 1)
        except Exception as e:
            self._write_failed(eq, "Family Link", str(e) or e.__class__.__name__, want, gen)
            return
        if moved():
            return
        ok, seen = self._fl_confirm(child, dev, d, want)
        if ok is False:
            self._write_failed(eq, "Family Link", f"non confirmée par la relecture, état lu : {seen}", want, gen)
            return
        if ok and want.startswith("bonus@"):           # id not in Google's answer: taken from the reading
            v = man.device(child, dev)
            items = self._fl_own().get(dev, [])
            if v.get("override_id") and v.get("bonus_until") and not any(it[0] == v["override_id"] for it in items):
                self._fl_own_set(dev, items + [[v["override_id"], v["bonus_until"]]])
        self._fail.pop(eid, None)
        self._dry.pop(eid, None)
        with self._lock:
            if self._gen.get(eid, 0) != gen:
                self.store.set_equipment(eid, platform_state=None)
                self._wake.set()
                return
            self.store.set_equipment(eid, platform_state=want, platform_ts=time.time())
        tail = "" if ok else " (relecture impossible)"
        if was == "minuit":
            self.store.record_event(self._src(eq), "info", f"{eq['name']} : Family Link : {what} (reposé après minuit)"
                                                          f"{tail}")
        elif was is not None:
            self.store.record_event(self._src(eq), "info",
                                    f"{eq['name']} : ré-application : blocage rétabli (état lu : {was}){tail}")
        else:
            self.store.record_event(self._src(eq), "ok", f"{eq['name']} : {'autorisé' if d.allowed else 'bloqué'} "
                                                        f"({d.reason}), Family Link : {what}{tail}")

    def _fl_confirm(self, child: str, dev: str, d: Decision, want: str) -> tuple[bool | None, str | None]:
        """(confirmed, state read): True / False, or None when it could not be read again."""
        seen = None
        for delay in self._fl_verify_s:
            if delay and self._stop.wait(delay):
                return None, None
            try:
                self.familylink.read(force=True)
            except Exception:
                return None, None
            v = self.familylink.device(child, dev)
            if not v.get("healthy") or v.get("locked") is None:
                return None, None
            bu = v.get("bonus_until")
            seen = f"bonus jusqu'à {self._hhmm(bu)}" if bu else "verrouillé" if v["locked"] else "déverrouillé"
            if want == "blocked":
                ok = v["locked"] is True
            elif want == "allowed":
                ok = v["locked"] is False
            else:
                ok = bool(bu) and abs(bu - (d.until or 0)) <= FL_BONUS_TOL_S
            if ok:
                return True, seen
        return False, seen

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
        self._apply_familylink()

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

    def _apply_familylink(self) -> None:
        if self.familylink is not None:
            self.familylink.apply(self.get("familylink_url") or None, self.get("familylink_api_key") or None,
                                  getattr(self.cfg, "familylink_google_api_key", None))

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
            "familylink": {"available": self.familylink is not None,
                           "url": self.get("familylink_url"), "url_source": src("familylink_url"),
                           "api_key_set": bool(self.get("familylink_api_key")),
                           "api_key_source": src("familylink_api_key"),
                           "google_key_set": bool(getattr(self.cfg, "familylink_google_api_key", None)),
                           "email": self.get("familylink_email"),
                           "status": self.familylink.status() if self.familylink is not None else None},
            "equipment": self.equipment_status(),
            "platforms": [{"id": p, "label": PLATFORM_LABEL[p], "read_only": p in READ_ONLY} for p in PLATFORMS],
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

    # -- Family Link settings ------------------------------------------------------
    def update_familylink(self, url: Any, api_key: Any, email: Any) -> None:
        """Address of the login service, its API key (empty = keep) and the parent account's email
        (display only). No Google password here: the parent signs in on the service's own page."""
        if not isinstance(url, str) or not isinstance(api_key, (str, type(None))) \
                or not isinstance(email, (str, type(None))):
            raise ValueError("Family Link : adresse, clé et email en texte")
        url = url.strip().rstrip("/")
        if url:
            u = urllib.parse.urlsplit(url)
            if (u.scheme not in ("http", "https") or not u.hostname or u.query or u.fragment or len(url) > 200
                    or u.username is not None or u.password is not None or u.path not in ("", "/")):
                raise ValueError("Family Link : adresse du service attendue, ex. http://<nas>:8099")
        key = (api_key or "").strip()
        if url and url != self.get("familylink_url") and self.get("familylink_api_key") and not key:
            # the saved key is never sent to another address than the one it was entered for
            raise ValueError("Family Link : nouvelle adresse du service, ressaisir la clé d'API")
        if key and (len(key) > 200 or any(c.isspace() or not c.isprintable() for c in key)):
            raise ValueError("Family Link : clé d'API invalide")
        email = (email or "").strip()
        if email and (len(email) > 100 or "@" not in email or any(c.isspace() for c in email)):
            raise ValueError("Family Link : adresse email invalide")
        values: dict[str, str | None] = {"familylink_url": url, "familylink_email": email}
        if key:
            values["familylink_api_key"] = key
        self.store.set_settings(values)
        self._apply_familylink()
        log.info("settings: Family Link service %s, key %s", "set" if url else "cleared",
                 "changed" if key else "kept")
        self.store.record_event("familylink", "info", f"réglages : Family Link enregistré (service "
                                f"{url or 'non renseigné'}, clé {'changée' if key else 'inchangée'})")

    def familylink_login_start(self) -> dict[str, str]:
        """« Se connecter à Google »: the agent (server side, with the key) asks the login service
        to open the Google sign-in; the page only gets the noVNC address. The key never goes to
        the browser."""
        if self.familylink is None:
            raise ValueError("module Family Link absent de cette image")
        if not self.familylink.configured:
            raise ValueError(f"Family Link : {self.familylink.missing}")
        return self.familylink.start_auth()

    def familylink_auth_status(self) -> dict[str, Any]:
        if self.familylink is None:
            raise ValueError("module Family Link absent de cette image")
        return self.familylink.auth_status()

    def familylink_refresh(self) -> dict[str, Any]:
        if self.familylink is None:
            raise ValueError("module Family Link absent de cette image")
        if not self.familylink.configured:
            raise ValueError(f"Family Link : {self.familylink.missing}")
        return self.familylink.refresh()

    def familylink_forget(self) -> None:
        """Forgets the service key (the equipment keep their child and device)."""
        self.store.set_settings({"familylink_api_key": ""})
        self._apply_familylink()
        log.info("settings: Family Link key forgotten")
        self.store.record_event("familylink", "info", "réglages : clé du service Family Link effacée")

    def nintendo_logout(self) -> None:
        self.store.set_settings({"nintendo_session_token": "", "nintendo_consoles": None, "nintendo_device_id": ""})
        self._apply_nintendo()
        log.info("settings: Nintendo account disconnected")
        self.store.record_event("agent", "info", "réglages : compte Nintendo déconnecté")
