"""Settings editable from the page, saved in the database, applied without restart.

A value saved from the page overrides the environment (.env of the stack); the environment
stays the starting value. Secrets (box password, Nintendo token) are never sent back to the page.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import re
import time
from datetime import datetime
from typing import Any

from .bbox.client import BboxClient
from .enforcer import MODES

log = logging.getLogger(__name__)

MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
SECRETS = ("bbox_password", "nintendo_session_token", "ps4_psn_tokens")
NINTENDO_FRESH_S = 300        # older Nintendo data: the console's profile applies again
# Internet stays open while a console command waits for the console (Nintendo applies a change
# only once the console fetched it; seen on 2026-11-14: a +30 min accepted by Nintendo stayed
# pending while the box kept the console cut). The service tracks the command (and gives up
# after 10 min); this short grace only covers the few seconds before it is registered.
SEND_GRACE_S = 30
TV_CHOICES = (30, 60, 120, 180)   # « +N » on the TV: Internet open N more minutes, then back to its planning
PHONE_CHOICES = (30, 60, 120)     # « +N » on a child's phone, each phone on its own timer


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
            "nintendo_macs": ",".join(sorted(cfg.nintendo_macs)),
            "nintendo_device_id": cfg.nintendo_device_id or "",
            "ps4_macs": ",".join(sorted(cfg.ps4_macs)),
            "tv_macs": "",
            "phone_macs": "",
        }
        self._nmacs: frozenset[str] = frozenset()
        self._ps4macs: frozenset[str] = frozenset()
        self._tvmacs: frozenset[str] = frozenset()
        self._phonemacs: frozenset[str] = frozenset()
        self._grace_until = 0.0
        ctx.override = enforcer.override = self.console_rule
        ctx.override_until = self.console_until
        if nintendo is not None:                  # the console mode survives restarts
            nintendo.mode_get = self.console_mode
            nintendo.mode_set = self.save_console_mode
            nintendo.on_event = lambda level, msg: store.record_event("switch", level, msg)
        if ps4 is not None:                       # PSN token + chosen child survive restarts
            ps4.tokens_get = self.ps4_tokens
            ps4.tokens_set = self.save_ps4_tokens
            ps4.member_get = self.ps4_member
            ps4.member_set = self.save_ps4_member
            ps4.mode_get = self.ps4_mode
            ps4.mode_set = self.save_ps4_mode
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

    @property
    def nintendo_macs(self) -> frozenset[str]:
        return self._nmacs

    @property
    def ps4_macs(self) -> frozenset[str]:
        return self._ps4macs

    @property
    def tv_macs(self) -> frozenset[str]:
        return self._tvmacs

    @property
    def phone_macs(self) -> frozenset[str]:
        return self._phonemacs

    # -- console rule: Internet follows the Nintendo state --------------------
    def _console(self, fresh: bool = True) -> dict[str, Any] | None:
        n = self.nintendo
        if n is None or not n.configured:
            return None
        st = n.status()
        c, ok = st.get("console"), st.get("last_ok_ts")
        if not c or (fresh and (not ok or time.time() - ok > NINTENDO_FRESH_S)):
            return None
        return c

    def console_changing(self) -> None:
        """Called before sending a change to Nintendo: opens the console's Internet so it can fetch it."""
        self._grace_until = time.time() + SEND_GRACE_S

    def _waiting_sync(self) -> bool:
        n = self.nintendo
        if n is not None and n.configured and n.waiting:
            return True
        return time.time() < self._grace_until

    def console_mode(self) -> dict | None:
        raw = self.store.settings().get("console_mode")
        return json.loads(raw) if raw else None

    def save_console_mode(self, mode: dict) -> None:
        self.store.set_settings({"console_mode": json.dumps(mode)})

    def ps4_mode(self) -> dict | None:
        raw = self.store.settings().get("ps4_mode")
        return json.loads(raw) if raw else None

    def save_ps4_mode(self, mode: dict) -> None:
        self.store.set_settings({"ps4_mode": json.dumps(mode)})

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

    def console_rule(self, mac: str) -> tuple[bool, str] | None:
        """(allowed, reason) for the Nintendo Switch's network device, or None to apply its
        profile. The PS4 no longer uses the box Internet rule: its control is done entirely in
        Sony's cloud (play-time limit + FORCE_LOGOUT), and the console must stay online for it.
        The TV follows its planning, except during added time (« +N »): Internet open until then.
        A child's phone does the same, with its own timer."""
        if mac in self._phonemacs:
            until = self.phone_until(mac)
            if until is None:
                return None
            return True, f"téléphone : temps ajouté jusqu'à {self._hhmm(until)}"
        if mac in self._tvmacs:
            until = self.tv_until()
            if until is None:
                return None
            return True, f"TV : temps ajouté jusqu'à {self._hhmm(until)}"
        if mac not in self._nmacs:
            return None
        if self._waiting_sync():
            return True, "console : en attente de synchronisation avec Nintendo"
        mode = (self.console_mode() or {}).get("mode")
        if mode is None:                          # before the first choice: from the Nintendo state
            c = self._console()
            if c is None:
                return None
            mode = "unlocked" if c["limit_min"] is None else "blocked"
        if mode == "blocked":
            return False, "console bloquée"
        if mode == "unlocked":
            return None
        c = self._console()
        if c is None:
            return True, "temps ajouté (données Nintendo en attente)"
        if c.get("remaining_min"):
            return True, f"temps ajouté : {c['remaining_min']} min de jeu restantes"
        return False, "temps ajouté écoulé"

    def console_until(self, mac: str) -> float | None:
        if mac in self._phonemacs:
            return self.phone_until(mac)
        if mac in self._tvmacs:
            return self.tv_until()
        if mac not in self._nmacs or self._waiting_sync():
            return None
        if (self.console_mode() or {}).get("mode") != "extra":
            return None
        c = self._console()
        return c.get("ends_at") if c else None

    # -- TV: planning + added time -------------------------------------------
    def _hhmm(self, ts: float) -> str:
        return datetime.fromtimestamp(ts, getattr(self.ctx, "tz", None)).strftime("%H:%M")

    def tv_until(self) -> float | None:
        """End of the TV's added time (epoch), or None. Clears it once over (back to the planning)."""
        raw = self.store.settings().get("tv_extra")
        if not raw:
            return None
        until = float(json.loads(raw).get("until") or 0)
        if until > time.time():
            return until
        self.store.set_settings({"tv_extra": None})
        self.store.record_event("tv", "info", "TV : fin du temps ajouté, retour au planning")
        return None

    def tv_profile_id(self) -> int | None:
        raw = self.store.settings().get("tv_profile_id")
        return int(raw) if raw else None

    def tv_status(self) -> dict[str, Any]:
        pid = self.tv_profile_id()
        p = self.store.profile(pid) if pid is not None else None
        return {"configured": bool(self._tvmacs), "macs": sorted(self._tvmacs),
                "profile_id": p.id if p else None, "profile_name": p.name if p else None,
                "until": self.tv_until(), "extra_choices": list(TV_CHOICES)}

    def update_tv(self, macs: Any, profile_id: Any) -> None:
        """Which network device(s) are the TV, and the planning they follow outside added time."""
        macs = parse_macs(macs)
        if profile_id is not None and (isinstance(profile_id, bool) or not isinstance(profile_id, int)):
            raise ValueError("planning : identifiant entier attendu")
        if profile_id is not None and self.store.profile(profile_id) is None:
            raise ValueError("planning inconnu")
        prot = [m for m in macs if m in self.enforcer.protected]
        if prot:
            raise ValueError(f"appareil protégé, toujours « Pas de restriction » : {', '.join(prot)}")
        phones = [m for m in macs if m in self._phonemacs]
        if phones:
            raise ValueError(f"déjà réglé comme téléphone d'enfant : {', '.join(phones)}")
        if profile_id is not None:
            for m in macs:
                try:
                    self.store.assign(m, profile_id)
                except KeyError:
                    raise ValueError(f"appareil inconnu de la box : {m}") from None
        self.store.set_settings({"tv_macs": ",".join(macs),
                                 "tv_profile_id": str(profile_id) if profile_id is not None else None})
        self._tvmacs = frozenset(macs)
        name = self.store.profile(profile_id).name if profile_id is not None else None
        self.store.record_event("tv", "info", f"réglages : TV liée à {len(macs)} fiche(s) réseau"
                                + (f", planning « {name} »" if name else ""))

    def tv_add(self, minutes: Any) -> dict[str, Any]:
        """« +N »: Internet open N more minutes (added to time already running), then the planning."""
        if isinstance(minutes, bool) or minutes not in TV_CHOICES:
            raise ValueError(f"minutes attendues : {', '.join(map(str, TV_CHOICES))}")
        if not self._tvmacs:
            raise ValueError("aucune fiche réseau choisie pour la TV (Réglages → TV)")
        until = max(time.time(), self.tv_until() or 0) + minutes * 60
        self.store.set_settings({"tv_extra": json.dumps({"until": until})})
        self.store.record_grant("tv", minutes)
        self.store.record_event("tv", "ok", f"TV : +{minutes} min, Internet ouvert jusqu'à {self._hhmm(until)}")
        return self.tv_status()

    def tv_cancel(self) -> dict[str, Any]:
        """Back to the planning now."""
        if self.store.settings().get("tv_extra"):
            self.store.set_settings({"tv_extra": None})
            self.store.record_event("tv", "info", "TV : temps ajouté annulé, retour au planning")
        return self.tv_status()

    # -- children's phones: own planning + added time, one timer per phone -------
    def _phone_extras(self) -> dict[str, float]:
        raw = self.store.settings().get("phone_extra")
        return {m: float(u) for m, u in json.loads(raw).items()} if raw else {}

    def _save_phone_extras(self, extras: dict[str, float]) -> None:
        self.store.set_settings({"phone_extra": json.dumps(extras) if extras else None})

    def _phone_name(self, mac: str) -> str:
        h = next((d for d in self.store.hosts() if d["mac"] == mac), None)
        return (h.get("nickname") or h.get("hostname") or mac) if h else mac

    def phone_until(self, mac: str) -> float | None:
        """End of this phone's added time (epoch), or None. Clears it once over (back to its planning)."""
        extras = self._phone_extras()
        until = extras.get(mac)
        if until is None:
            return None
        if until > time.time():
            return until
        del extras[mac]
        self._save_phone_extras(extras)
        self.store.record_event("phone", "info", f"téléphone {self._phone_name(mac)} : fin du temps ajouté, "
                                                 "retour au planning")
        return None

    def phone_status(self) -> dict[str, Any]:
        return {"configured": bool(self._phonemacs), "macs": sorted(self._phonemacs),
                "until": {m: u for m in sorted(self._phonemacs) if (u := self.phone_until(m)) is not None},
                "extra_choices": list(PHONE_CHOICES)}

    def update_phones(self, macs: Any) -> None:
        """Which network devices are the children's phones (each keeps its own planning)."""
        macs = parse_macs(macs)
        prot = [m for m in macs if m in self.enforcer.protected]
        if prot:
            raise ValueError(f"appareil protégé, toujours « Pas de restriction » : {', '.join(prot)}")
        known = {d["mac"] for d in self.store.hosts()}
        unknown = [m for m in macs if m not in known]
        if unknown:
            raise ValueError(f"appareil inconnu de la box : {', '.join(unknown)}")
        others = [m for m in macs if m in self._tvmacs or m in self._nmacs or m in self._ps4macs]
        if others:
            raise ValueError(f"déjà réglé comme TV ou console : {', '.join(others)}")
        self.store.set_settings({"phone_macs": ",".join(macs)})
        self._phonemacs = frozenset(macs)
        extras = self._phone_extras()                 # added time of a phone no longer listed: dropped
        kept = {m: u for m, u in extras.items() if m in self._phonemacs}
        if kept != extras:
            self._save_phone_extras(kept)
        self.store.record_event("phone", "info", f"réglages : {len(macs)} téléphone(s) d'enfant")

    def _need_phone(self, mac: Any) -> str:
        if not isinstance(mac, str) or mac.lower() not in self._phonemacs:
            raise ValueError("appareil non déclaré comme téléphone d'enfant (Réglages → Téléphones)")
        return mac.lower()

    def phone_add(self, mac: Any, minutes: Any) -> dict[str, Any]:
        """« +N » on one phone: Internet open N more minutes (added to time already running), then its planning."""
        if isinstance(minutes, bool) or minutes not in PHONE_CHOICES:
            raise ValueError(f"minutes attendues : {', '.join(map(str, PHONE_CHOICES))}")
        mac = self._need_phone(mac)
        until = max(time.time(), self.phone_until(mac) or 0) + minutes * 60
        extras = self._phone_extras()
        extras[mac] = until
        self._save_phone_extras(extras)
        self.store.record_grant("phone", minutes)
        self.store.record_event("phone", "ok", f"téléphone {self._phone_name(mac)} : +{minutes} min, "
                                               f"Internet ouvert jusqu'à {self._hhmm(until)}")
        return self.phone_status()

    def phone_cancel(self, mac: Any) -> dict[str, Any]:
        """Back to this phone's planning now."""
        mac = self._need_phone(mac)
        extras = self._phone_extras()
        if extras.pop(mac, None) is not None:
            self._save_phone_extras(extras)
            self.store.record_event("phone", "info", f"téléphone {self._phone_name(mac)} : temps ajouté annulé, "
                                                     "retour au planning")
        return self.phone_status()

    # -- start ---------------------------------------------------------------
    def apply_all(self) -> None:
        """At start: pushes the effective settings into the running parts."""
        self.client.reconfigure(self.bbox_password, self.get("bbox_ip") or None)
        self._apply_enforce(self.get("enforce"))
        self._apply_protected(parse_macs(self.get("protected_macs")))
        self._nmacs = frozenset(parse_macs(self.get("nintendo_macs")))
        self._ps4macs = frozenset(parse_macs(self.get("ps4_macs")))
        self._tvmacs = frozenset(parse_macs(self.get("tv_macs")))
        self._phonemacs = frozenset(parse_macs(self.get("phone_macs")))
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
            "tv": self.tv_status(),
            "phones": self.phone_status(),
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

    def update_nintendo(self, macs: Any, device_id: Any) -> None:
        macs = parse_macs(macs)
        if device_id is not None and not isinstance(device_id, str):
            raise ValueError("identifiant de console : texte attendu")
        old_id = self.get("nintendo_device_id") or None
        self.store.set_settings({"nintendo_macs": ",".join(macs), "nintendo_device_id": (device_id or "").strip()})
        self._nmacs = frozenset(macs)
        if (device_id or None) != old_id:
            self._apply_nintendo()
        self.store.record_event("agent", "info", f"réglages : console liée à {len(macs)} fiche(s) réseau")

    def update_ps4(self, macs: Any) -> None:
        macs = parse_macs(macs)
        self.store.set_settings({"ps4_macs": ",".join(macs)})
        self._ps4macs = frozenset(macs)
        self.store.record_event("ps4", "info", f"réglages : PS4 liée à {len(macs)} fiche(s) réseau")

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
            self.store.set_settings({"ps4_mode": None})       # fresh mode when the child changes
        self._apply_ps4()
        self.store.record_event("ps4", "info", f"réglages : compte PS4 = {child.get('name')}")

    def ps4_logout(self) -> None:
        # keep the MAC links; drop the PSN token, the chosen child and the saved mode
        self.store.set_settings({"ps4_psn_tokens": "", "ps4_psn_member": "", "ps4_mode": None})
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
        log.info("settings: Nintendo account connected (%d console(s))", len(consoles))
        self.store.record_event("agent", "ok", f"réglages : compte Nintendo connecté ({len(consoles)} console(s))")
        return consoles

    def nintendo_logout(self) -> None:
        self.store.set_settings({"nintendo_session_token": "", "nintendo_consoles": None, "nintendo_device_id": ""})
        self._apply_nintendo()
        log.info("settings: Nintendo account disconnected")
        self.store.record_event("agent", "info", "réglages : compte Nintendo déconnecté")
