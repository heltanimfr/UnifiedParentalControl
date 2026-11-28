"""HTTP API for the Android app (and a test page).

The API writes to the agent's own database only (nicknames, profiles,
assignments). Applying the profiles to the box is the enforcer's job
(enforcer.py), according to its mode (off, dry, on).
"""
from __future__ import annotations

import hmac
import json
import logging
import re
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from .auth import COOKIE as AUTH_COOKIE, TooManyAttempts as AuthBlocked
from .activity import KBPS_TO_BYTES_PER_S, WINDOWS_MIN, activity, plausible
from .profiles import Profile, Window, fmt_min, is_allowed, next_change, parse_hhmm
from .store.db import Store

log = logging.getLogger(__name__)

MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
NICKNAME_MAX = 40
HEALTH_MARGIN_S = 30          # /api/health is 503 when the last box read is older than 3 polls + this


class Ctx:
    """What the views need besides the store."""

    def __init__(self, protected: frozenset[str] = frozenset(), tz: str = "Europe/Paris",
                 clock=None) -> None:
        self.protected = frozenset(m.lower() for m in protected)
        self.override = None            # console rule (see enforcer.plan), set by Runtime
        self.override_until = None      # mac -> estimated end of the open period (epoch) or None
        self.tz = ZoneInfo(tz)
        self._clock = clock or time.time

    def now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), self.tz)


# -- views -------------------------------------------------------------------
def profile_to_dict(p: Profile, devices: int = 0) -> dict[str, Any]:
    return {"id": p.id, "name": p.name, "always_free": p.always_free, "system": p.system,
            "minutes_per_week": p.minutes_per_week(), "devices": devices,
            "windows": [{"day": w.day, "start": fmt_min(w.start), "end": fmt_min(w.end)} for w in p.windows]}


def _policy(store: Store, ctx: Ctx) -> tuple[dict[int, Profile], dict[str, int], int]:
    profiles = {p.id: p for p in store.profiles()}
    return profiles, store.assignments(), store.parents_id()


def effective_profile_id(mac: str, assign: dict[str, int], open_id: int, closed_id: int,
                         protected: frozenset[str]) -> int:
    """Protected -> « Pas de restriction » ; explicit choice -> it ; otherwise -> « Pas d'internet »."""
    if mac in protected:
        return open_id
    return assign.get(mac, closed_id)


def _enrich(d: dict[str, Any], profiles: dict[int, Profile], assign: dict[str, int], parents: int,
            ctx: Ctx, now: datetime) -> dict[str, Any]:
    closed = next(pid for pid, p in profiles.items() if p.system == 2)
    protected = d["mac"] in ctx.protected
    pid = effective_profile_id(d["mac"], assign, parents, closed, ctx.protected)
    p = profiles[pid]
    d = dict(d)
    d["protected"] = protected
    d["profile_id"] = p.id
    d["profile_name"] = p.name
    d["profile_default"] = not protected and d["mac"] not in assign   # « Pas d'internet » by default
    rule = None if protected or ctx.override is None else ctx.override(d["mac"])
    if rule is not None:
        allowed, reason = rule
        d["desired"] = "free" if allowed else "blocked"
        d["desired_by"] = "console"
        d["desired_reason"] = reason
        until = ctx.override_until(d["mac"]) if allowed and ctx.override_until else None
        d["desired_until"] = datetime.fromtimestamp(until, ctx.tz).isoformat(timespec="minutes") if until else None
        return d
    d["desired"] = "free" if is_allowed(p, now) else "blocked"
    d["desired_by"] = "profile"
    nc = next_change(p, now)
    d["desired_until"] = nc.isoformat(timespec="minutes") if nc else None
    return d


def build_devices(store: Store, link: str | None, ctx: Ctx | None = None) -> list[dict[str, Any]]:
    ctx = ctx or Ctx()
    profiles, assign, parents = _policy(store, ctx)
    now = ctx.now()
    devs = [_enrich(d, profiles, assign, parents, ctx, now) for d in store.hosts()]
    if link == "wifi":
        devs = [d for d in devs if d["is_wifi"]]
    elif link == "ethernet":
        devs = [d for d in devs if not d["is_wifi"]]
    devs.sort(key=lambda d: (not d["active"], d["link"], d.get("nickname") or d["hostname"]))
    return devs


def _ident(d: dict[str, Any]) -> dict[str, Any]:
    keys = ("mac", "ip", "nickname", "hostname", "link", "active", "rssi", "device_type", "manufacturer",
            "parental_enable", "parental_status", "protected", "profile_id", "profile_name", "profile_default",
            "desired", "desired_until")
    out = {k: d.get(k) for k in keys}
    out["name"] = d.get("nickname") or d["hostname"]
    return out


def build_activity(store: Store, window: str, poll_hosts_s: float, now: float | None = None,
                   ctx: Ctx | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    ctx = ctx or Ctx()
    all_hosts = {d["mac"]: d for d in build_devices(store, None, ctx)}
    if window == "now":
        items = []
        for d in all_hosts.values():
            if d["is_wifi"] and d["active"]:
                tx, rx = plausible(d["tx_usage"], d["rx_usage"])
                items.append({**_ident(d), "tx": tx / 1000, "rx": rx / 1000, "total": (tx + rx) / 1000})
        unit = "Mbit/s"
    else:
        minutes = int(window) if window.isdigit() else -1
        if minutes not in WINDOWS_MIN:
            raise ValueError(f"window must be now or one of {WINDOWS_MIN}")
        vols = activity(store.samples_since(now - minutes * 60), now, max_gap_s=3 * poll_hosts_s)
        k = KBPS_TO_BYTES_PER_S
        items = []
        for mac, v in vols.items():
            d = all_hosts.get(mac)
            if d and d["is_wifi"]:
                items.append({**_ident(d), "tx": v["tx"] * k, "rx": v["rx"] * k, "total": v["total"] * k,
                              "samples": v["samples"]})
        unit = "bytes (estimated)"
    items.sort(key=lambda i: i["total"], reverse=True)
    return {"window": window, "unit": unit, "generated_at": now, "devices": items}


# Connection-time windows offered by the « Temps » view (hours).
USAGE_WINDOWS_H = {"12h": 12, "24h": 24, "48h": 48, "168h": 168}


def build_usage(store: Store, window: str, poll_hosts_s: float = 10.0, retention_s: float = 24 * 3600,
                now: float | None = None, ctx: Ctx | None = None) -> dict[str, Any]:
    """Connection time per restricted device + « +N » added on the consoles, over a rolling window.

    « Restricted » = every device except those on « Pas de restriction » (protected or chosen).
    Connection time comes from the hourly presence buckets; only devices seen in the window are listed.
    The leading partial hour may over-count by up to one hour (hourly resolution).
    Traffic volume is added where it exists: Wi-Fi only (the box gives no per-device Ethernet volume),
    and only over the kept samples (~`retention_s`), so it is capped when the window is longer."""
    now = time.time() if now is None else now
    ctx = ctx or Ctx()
    hours = USAGE_WINDOWS_H.get(window)
    if hours is None:
        raise ValueError(f"window must be one of {sorted(USAGE_WINDOWS_H)}")
    window_s = hours * 3600
    since_ts = now - window_s
    presence = store.presence_since(int(since_ts // 3600))
    # Per-device traffic volume (bytes), over whatever samples are kept (<= retention).
    traffic_s = min(window_s, retention_s)
    vols = activity(store.samples_since(now - traffic_s), now, max_gap_s=3 * poll_hosts_s)
    open_id = store.parents_id()
    by_mac = {d["mac"]: d for d in build_devices(store, None, ctx)}
    devices = []
    for mac, seconds in presence.items():
        d = by_mac.get(mac)
        if not d or d["profile_id"] == open_id:        # unknown or « Pas de restriction » -> skip
            continue
        v = vols.get(mac)
        traffic = round(v["total"] * KBPS_TO_BYTES_PER_S) if (v and d["is_wifi"]) else None
        devices.append({**_ident(d), "connected_s": round(seconds), "traffic_bytes": traffic})
    devices.sort(key=lambda i: i["connected_s"], reverse=True)
    added: dict[str, dict[str, int]] = {"switch": {"minutes": 0, "count": 0},
                                        "ps4": {"minutes": 0, "count": 0},
                                        "tv": {"minutes": 0, "count": 0},
                                        "phone": {"minutes": 0, "count": 0}}
    for g in store.grants_since(since_ts):
        a = added.get(g["console"])
        if a is not None:
            a["minutes"] += int(g["minutes"])
            a["count"] += 1
    return {"window": window, "generated_at": now, "window_seconds": window_s,
            "traffic_window_s": traffic_s, "traffic_capped": window_s > retention_s,
            "devices": devices, "added": added}


def build_profiles(store: Store, ctx: Ctx | None = None) -> list[dict[str, Any]]:
    ctx = ctx or Ctx()
    profiles, assign, parents = _policy(store, ctx)
    closed = store.closed_id()
    counts: dict[int, int] = {}
    for d in store.hosts():
        pid = effective_profile_id(d["mac"], assign, parents, closed, ctx.protected)
        counts[pid] = counts.get(pid, 0) + 1
    return [profile_to_dict(p, counts.get(p.id, 0)) for p in profiles.values()]


def profile_from_body(pid: int, body: dict[str, Any]) -> Profile:
    name = body.get("name")
    if not isinstance(name, str):
        raise ValueError("name is required")
    always_free = bool(body.get("always_free", False))
    ws = []
    for w in body.get("windows") or []:
        if not isinstance(w, dict):
            raise ValueError("each window is {day, start, end}")
        ws.append(Window(int(w["day"]), parse_hhmm(str(w["start"])), parse_hhmm(str(w["end"]))))
    return Profile(id=pid, name=name, always_free=always_free, windows=tuple(ws))


# -- HTTP --------------------------------------------------------------------
def build_journal(store: Store, limit: int = 200, routine: bool = False) -> list[dict[str, Any]]:
    """Exchanges of the agent, newest first: box writes (actions) + Nintendo, box reads, settings (events).
    routine=False leaves out the rewrites the enforcer sends every minute."""
    items = [{"ts": e["ts"], "source": e["source"], "level": e["level"], "message": e["message"]}
             for e in store.events(limit)]
    for a in store.actions(limit, changes_only=not routine):
        res = a["result"]
        level = "error" if res.startswith("échec") else "info" if res == "simulation" else "ok"
        items.append({"ts": a["ts"], "source": "box", "level": level,
                      "message": f"{a['name']} → Internet {'coupé' if a['cut'] else 'autorisé'} : {a['reason']}"
                                 + ("" if res == "ok" else f" ({res})")})
    items.sort(key=lambda i: i["ts"], reverse=True)
    return items[:limit]


def make_handler(store: Store, collector, token: str | None, poll_hosts_s: float, ctx: Ctx | None = None,
                 enforcer=None, runtime=None, auth=None):
    ctx = ctx or Ctx()

    def nintendo():
        n = runtime.nintendo if runtime else None
        return n if n is not None and n.configured else None

    def nintendo_status() -> dict[str, Any]:
        if nintendo() is None:
            return {"configured": False}
        return {**nintendo().status(), "macs": sorted(runtime.nintendo_macs)}

    def ps4():
        p = runtime.ps4 if runtime else None
        return p if p is not None and p.configured else None

    def ps4_status() -> dict[str, Any]:
        if ps4() is None:
            return {"configured": False}
        return {**ps4().status(), "macs": sorted(runtime.ps4_macs)}

    def devices(link: str | None) -> list[dict[str, Any]]:
        devs = build_devices(store, link, ctx)
        nmacs = runtime.nintendo_macs if nintendo() else frozenset()
        pmacs = runtime.ps4_macs if ps4() else frozenset()
        tmacs = runtime.tv_macs if runtime else frozenset()
        phmacs = runtime.phone_macs if runtime else frozenset()
        acl = getattr(collector, "mac_filter", None)
        for d in devs:
            d["console"] = ("nintendo" if d["mac"] in nmacs else "ps4" if d["mac"] in pmacs
                            else "tv" if d["mac"] in tmacs else "phone" if d["mac"] in phmacs else False)
            # Wi-Fi MAC filtering: "allowed" / "denied", None when off or not read (Ethernet: not concerned)
            d["mac_filter"] = (("allowed" if d["mac"] in acl["macs"] else "denied")
                               if acl and acl["enable"] and d["is_wifi"] else None)
        return devs

    def open_console_first() -> None:
        """The console only gets a Nintendo change while online: open its Internet before sending it."""
        runtime.console_changing()
        if enforcer is not None:
            enforcer.poke()

    def settings_view() -> dict[str, Any]:
        out = runtime.public()
        out["box"].update({"last_ok_ts": collector.last_ok_ts, "last_error": collector.last_error})
        out["enforce"].update(enforcement())
        try:
            out["nintendo"]["status"] = nintendo_status()
        except Exception as e:
            out["nintendo"]["status"] = {"configured": True, "console": None, "last_error": str(e)}
        return out

    def settings_call(fn, *args):
        """Runs a settings change; returns (code, body)."""
        if runtime is None:
            return 404, {"error": "settings not available"}
        try:
            res = fn(*args)
        except ValueError as e:
            return 400, {"error": str(e)}
        except Exception as e:                  # box or Nintendo refused / unreachable
            log.warning("settings change failed: %s", e)
            return 502, {"error": str(e) or e.__class__.__name__}
        return 200, {"settings": settings_view(), **({"result": res} if res is not None else {})}

    def enforcement() -> dict[str, Any]:
        if enforcer is None:
            return {"mode": "off", "scheduler_ok": None, "last_run": None, "last_error": None}
        return enforcer.status()

    class Handler(BaseHTTPRequestHandler):
        server_version = "pchome-agent"

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("%s - " + fmt, self.address_string(), *args)

        def _send(self, code: int, body: bytes, ctype: str, headers: dict[str, str] | None = None) -> None:
            self.send_response(code)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: Any, headers: dict[str, str] | None = None) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8", headers)

        def _cookie(self, name: str) -> str | None:
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == name:
                    return v
            return None

        def _authorized(self) -> bool:
            """Open when neither a token nor a login is configured; otherwise the bearer token
            (scripts) or a valid session cookie (page) is required."""
            if not token and auth is None:
                return True
            if token and hmac.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()):
                return True
            return auth is not None and auth.valid(self._cookie(AUTH_COOKIE))

        def _session_routes(self) -> bool:
            """/api/session, /api/login, /api/logout: answered before the authorization check."""
            path = urlparse(self.path).path
            if path == "/api/session" and self.command == "GET":
                self._json(200, {"auth_required": auth is not None or bool(token),
                                 "logged_in": self._authorized(), "user": auth.user if auth else None})
                return True
            if path == "/api/login" and self.command == "POST":
                if auth is None:
                    self._json(404, {"error": "pas de connexion à configurer"})
                    return True
                try:
                    body = self._body()
                    value, max_age = auth.login(body.get("user", ""), body.get("password", ""),
                                                self.client_address[0])
                except AuthBlocked as e:
                    self._json(429, {"error": str(e)})
                    return True
                except ValueError as e:
                    self._json(401, {"error": str(e)})
                    return True
                self._json(200, {"logged_in": True, "user": auth.user},
                           {"Set-Cookie": f"{AUTH_COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"})
                return True
            if path == "/api/logout" and self.command == "POST":
                self._json(200, {"logged_in": False},
                           {"Set-Cookie": f"{AUTH_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"})
                return True
            return False

        def _body(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 65536:
                raise ValueError("body too large")
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("JSON object expected")
            return data

        def _parts(self) -> list[str]:
            return urlparse(self.path).path.strip("/").split("/")

        # GET -------------------------------------------------------------
        def do_GET(self) -> None:
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path in ("/", "/index.html"):
                page = resources.files("pchome_agent.web").joinpath("index.html").read_bytes()
                return self._send(200, page, "text/html; charset=utf-8")
            if url.path == "/api/health":
                ref = collector.last_ok_ts or getattr(collector, "started_ts", None)     # never read yet: since start
                stale = ref is not None and time.time() - ref > 3 * poll_hosts_s + HEALTH_MARGIN_S
                return self._json(503 if stale else 200, {"ok": not stale,
                                        "last_ok_ts": collector.last_ok_ts, "last_error": collector.last_error,
                                        "bbox_latency_s": collector.client.last_latency_s,
                                        "box_writes": enforcement()["mode"] == "on",
                                        "enforcement": enforcement()})
            if self._session_routes():
                return
            if not self._authorized():
                return self._json(401, {"error": "connexion requise"})
            try:
                if url.path == "/api/devices":
                    return self._json(200, {"devices": devices(q.get("link"))})
                if url.path == "/api/nintendo":
                    return self._json(200, nintendo_status())
                if url.path == "/api/ps4":
                    return self._json(200, ps4_status())
                if url.path == "/api/tv":
                    return self._json(200, runtime.tv_status() if runtime else {"configured": False})
                if url.path == "/api/phones":
                    return self._json(200, runtime.phone_status() if runtime else {"configured": False})
                if url.path == "/api/journal":
                    limit = min(int(q.get("limit", "200")), 1000)
                    return self._json(200, {"journal": build_journal(store, limit, q.get("routine") == "1")})
                if url.path == "/api/settings" and runtime is not None:
                    return self._json(200, settings_view())
                if url.path == "/api/activity":
                    return self._json(200, build_activity(store, q.get("window", "15"), poll_hosts_s, ctx=ctx))
                if url.path == "/api/usage":
                    return self._json(200, build_usage(store, q.get("window", "24h"), poll_hosts_s,
                                                       getattr(collector, "raw_retention_s", 24 * 3600), ctx=ctx))
                if url.path == "/api/profiles":
                    return self._json(200, {"profiles": build_profiles(store, ctx)})
                if url.path == "/api/actions":
                    limit = min(int(q.get("limit", "50")), 500)
                    return self._json(200, {"enforcement": enforcement(),
                                            "actions": store.actions(limit, q.get("all") != "1")})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(404, {"error": "not found"})

        # POST /api/profiles ------------------------------------------------
        def do_POST(self) -> None:
            if self._session_routes():
                return
            if not self._authorized():
                return self._json(401, {"error": "connexion requise"})
            parts = self._parts()
            if parts[:3] == ["api", "settings", "nintendo"] and runtime is not None:
                try:
                    body = self._body()
                except ValueError as e:
                    return self._json(400, {"error": f"bad body: {e}"})
                if parts[3:] == ["login"]:
                    if runtime.nintendo is None:
                        return self._json(404, {"error": "module Nintendo absent"})
                    return self._json(*settings_call(lambda: {"login_url": runtime.nintendo.login_start()}))
                if parts[3:] == ["login", "finish"]:
                    return self._json(*settings_call(runtime.nintendo_login_finish, body.get("url")))
                return self._json(404, {"error": "not found"})
            if parts != ["api", "profiles"]:
                return self._json(404, {"error": "not found"})
            try:
                pid = store.save_profile(profile_from_body(0, self._body()))
            except (ValueError, KeyError, TypeError) as e:
                return self._json(400, {"error": str(e)})
            return self._json(201, profile_to_dict(store.profile(pid)))

        # PUT ---------------------------------------------------------------
        def do_PUT(self) -> None:
            if not self._authorized():
                return self._json(401, {"error": "connexion requise"})
            parts = self._parts()
            try:
                body = self._body()
            except ValueError as e:
                return self._json(400, {"error": f"bad body: {e}"})
            # /api/profiles/<id>
            if len(parts) == 3 and parts[:2] == ["api", "profiles"] and parts[2].isdigit():
                pid = int(parts[2])
                cur = store.profile(pid)
                if not cur:
                    return self._json(404, {"error": "planning inconnu"})
                try:
                    p = profile_from_body(pid, body)
                    p = Profile(p.id, p.name, p.always_free, p.windows, system=cur.system)
                    store.save_profile(p)
                except (ValueError, KeyError, TypeError) as e:
                    return self._json(400, {"error": str(e)})
                return self._json(200, profile_to_dict(store.profile(pid)))
            # /api/settings/(box|enforce|protected|nintendo)
            if len(parts) == 3 and parts[:2] == ["api", "settings"] and runtime is not None:
                if parts[2] == "box":
                    return self._json(*settings_call(runtime.update_box, body.get("ip", ""), body.get("password")))
                if parts[2] == "enforce":
                    return self._json(*settings_call(runtime.update_enforce, body.get("mode")))
                if parts[2] == "protected":
                    return self._json(*settings_call(runtime.update_protected, body.get("macs")))
                if parts[2] == "nintendo":
                    return self._json(*settings_call(runtime.update_nintendo, body.get("macs", []),
                                                     body.get("device_id")))
                if parts[2] == "ps4":
                    return self._json(*settings_call(runtime.update_ps4, body.get("macs", [])))
                if parts[2] == "tv":
                    code, res = settings_call(runtime.update_tv, body.get("macs", []), body.get("profile_id"))
                    if code == 200 and enforcer is not None:
                        enforcer.poke()
                    return self._json(code, res)
                if parts[2] == "phones":
                    code, res = settings_call(runtime.update_phones, body.get("macs", []))
                    if code == 200 and enforcer is not None:
                        enforcer.poke()
                    return self._json(code, res)
                return self._json(404, {"error": "not found"})
            # /api/settings/ps4/connect {npsso} : connect PSN (Family Manager), list children
            if parts == ["api", "settings", "ps4", "connect"] and runtime is not None:
                return self._json(*settings_call(runtime.ps4_connect, body.get("npsso", "")))
            # /api/settings/ps4/select {member_id} : choose the controlled child account
            if parts == ["api", "settings", "ps4", "select"] and runtime is not None:
                return self._json(*settings_call(runtime.ps4_select, body.get("member_id", "")))
            # /api/nintendo/cancel-wait: stop waiting for the console (the command stays sent)
            if parts == ["api", "nintendo", "cancel-wait"]:
                if nintendo() is None:
                    return self._json(404, {"error": "Nintendo console not configured"})
                res = nintendo().cancel_wait()
                if enforcer is not None:
                    enforcer.poke()
                return self._json(200, {**res, "macs": sorted(runtime.nintendo_macs)})
            # /api/nintendo/end-extra : stop the « +N » now (back to blocked, as at its end)
            if parts == ["api", "nintendo", "end-extra"]:
                if nintendo() is None:
                    return self._json(404, {"error": "Nintendo console not configured"})
                try:
                    open_console_first()
                    res = nintendo().end_extra()
                    if enforcer is not None:
                        enforcer.poke()
                    return self._json(200, {**res, "macs": sorted(runtime.nintendo_macs)})
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                except Exception as e:          # Nintendo refused or unreachable
                    if enforcer is not None:
                        enforcer.poke()
                    return self._json(502, {"error": f"Nintendo : {e}"})
            # /api/nintendo/extra  {"minutes": 1..60}: play time from now, today only
            if parts == ["api", "nintendo", "extra"]:
                if nintendo() is None:
                    return self._json(404, {"error": "Nintendo console not configured"})
                try:
                    open_console_first()
                    res = nintendo().add_time(body.get("minutes"))
                    store.record_grant("switch", int(body.get("minutes")))
                    if enforcer is not None:
                        enforcer.poke()          # open Internet now, the console must fetch the grant
                    return self._json(200, {**res, "macs": sorted(runtime.nintendo_macs)})
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                except Exception as e:          # Nintendo refused or unreachable
                    if enforcer is not None:
                        enforcer.poke()
                    return self._json(502, {"error": f"Nintendo : {e}"})
            # /api/nintendo/limit  {"minutes": 0 (blocked) | 1..360 | null (no limit)}
            if parts == ["api", "nintendo", "limit"]:
                if nintendo() is None:
                    return self._json(404, {"error": "Nintendo console not configured"})
                minutes = body.get("minutes")
                if isinstance(minutes, bool) or not (minutes is None or isinstance(minutes, int)):
                    return self._json(400, {"error": "minutes must be an integer or null"})
                try:
                    open_console_first()
                    res = nintendo().set_limit(minutes)
                    if enforcer is not None:
                        enforcer.poke()
                    return self._json(200, {**res, "macs": sorted(runtime.nintendo_macs)})
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                except Exception as e:          # Nintendo refused or unreachable
                    if enforcer is not None:
                        enforcer.poke()
                    return self._json(502, {"error": f"Nintendo : {e}"})
            # /api/tv/(extra|cancel) : « +N » Internet on the TV, or back to its planning now
            if len(parts) == 3 and parts[:2] == ["api", "tv"] and parts[2] in ("extra", "cancel") and runtime is not None:
                try:
                    res = runtime.tv_add(body.get("minutes")) if parts[2] == "extra" else runtime.tv_cancel()
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                if enforcer is not None:
                    enforcer.poke()
                return self._json(200, res)
            # /api/phones/<mac>/(extra|cancel) : « +N » Internet on one child's phone, or back to its planning now
            if (len(parts) == 4 and parts[:2] == ["api", "phones"] and parts[3] in ("extra", "cancel")
                    and runtime is not None):
                try:
                    res = (runtime.phone_add(parts[2], body.get("minutes")) if parts[3] == "extra"
                           else runtime.phone_cancel(parts[2]))
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                if enforcer is not None:
                    enforcer.poke()
                return self._json(200, res)
            # /api/ps4/(limit|extra|end-extra|cancel-wait) : drive the child's PSN play-time limit
            if len(parts) == 3 and parts[:2] == ["api", "ps4"] and parts[2] in ("limit", "extra", "end-extra",
                                                                               "cancel-wait"):
                if ps4() is None:
                    return self._json(404, {"error": "PS4 not configured"})
                action = parts[2]
                try:
                    if action == "limit":
                        minutes = body.get("minutes")
                        if isinstance(minutes, bool) or not (minutes is None or isinstance(minutes, int)):
                            return self._json(400, {"error": "minutes must be an integer or null"})
                        res = ps4().set_limit(minutes)
                    elif action == "extra":
                        res = ps4().add_time(body.get("minutes"))
                        store.record_grant("ps4", int(body.get("minutes")))
                    elif action == "end-extra":
                        res = ps4().end_extra()
                    else:
                        res = ps4().cancel_wait()
                    return self._json(200, {**res, "macs": sorted(runtime.ps4_macs)})
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                except Exception as e:          # PSN refused or unreachable
                    return self._json(502, {"error": f"PS4 : {e}"})
            # /api/devices/<mac>/(nickname|profile)
            if len(parts) == 4 and parts[:2] == ["api", "devices"] and parts[3] in ("nickname", "profile"):
                mac = parts[2].lower()
                if not MAC_RE.match(mac):
                    return self._json(400, {"error": "bad MAC address"})
                if parts[3] == "nickname":
                    nickname = body.get("nickname")
                    if nickname is not None and not isinstance(nickname, str):
                        return self._json(400, {"error": "nickname must be a string"})
                    if nickname and len(nickname.strip()) > NICKNAME_MAX:
                        return self._json(400, {"error": f"nickname longer than {NICKNAME_MAX} characters"})
                    if not store.set_nickname(mac, nickname):
                        return self._json(404, {"error": "unknown device"})
                    return self._json(200, {"mac": mac, "nickname": (nickname or "").strip() or None})
                # profile
                if mac in ctx.protected:
                    return self._json(409, {"error": "appareil protégé : toujours sur « Pas de restriction »"})
                pid = body.get("profile_id")
                if pid is not None and not isinstance(pid, int):
                    return self._json(400, {"error": "profile_id must be an integer or null"})
                try:
                    store.assign(mac, pid)
                except KeyError:
                    return self._json(404, {"error": "appareil ou planning inconnu"})
                return self._json(200, {"mac": mac, "profile_id": pid})
            return self._json(404, {"error": "not found"})

        # DELETE /api/profiles/<id> -------------------------------------------
        def do_DELETE(self) -> None:
            if not self._authorized():
                return self._json(401, {"error": "connexion requise"})
            parts = self._parts()
            if parts == ["api", "settings", "nintendo"] and runtime is not None:
                return self._json(*settings_call(runtime.nintendo_logout))
            if parts == ["api", "settings", "ps4"] and runtime is not None:
                return self._json(*settings_call(runtime.ps4_logout))
            if not (len(parts) == 3 and parts[:2] == ["api", "profiles"] and parts[2].isdigit()):
                return self._json(404, {"error": "not found"})
            try:
                store.delete_profile(int(parts[2]))
            except KeyError:
                return self._json(404, {"error": "planning inconnu"})
            except ValueError as e:
                return self._json(409, {"error": str(e)})
            return self._json(200, {"deleted": int(parts[2])})

    return Handler


def serve(host: str, port: int, handler) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), handler)
    log.info("API listening on %s:%s", host, port)
    return httpd
