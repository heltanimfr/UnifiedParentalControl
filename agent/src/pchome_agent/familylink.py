"""Google Family Link (0.23, phase 3): children, their devices, the state applied today, and the
three writes pc-home needs: lock, unlock, extra time (bonus) and its cancellation.

There is no public Google API. Like the Family Link web app, this client replays the web session of
a parent Google account (a dedicated one), whose cookies are kept by a separate login service
(the « familylink-auth » container: Chromium, the parent signs in there by hand). The agent asks
that service for the cookies (GET /api/cookies, header X-API-Key), keeps them in memory only, and
signs each Google call with « Authorization: SAPISIDHASH <ts>_<sha1(ts SAPISID origin)> ».

Endpoints, headers, the SAPISIDHASH scheme, the layout of appliedTimeLimits and the bodies of the
writes come from the documentation and code of noiwid/HAFamilyLink (MIT licence,
https://github.com/noiwid/HAFamilyLink: GOOGLE_FAMILY_LINK_API_ANALYSIS.md,
custom_components/familylink/client/api.py). This is a small client of our own written from that
documentation, not a copy of the project.

Reads are GETs. The only POSTs to Google are the paths of WRITE_PATHS (an explicit allow list,
checked again by the transport): timeLimitOverrides:batchCreate (1 = lock, 4 = unlock, 10 = bonus)
and timeLimitOverride/{id}?$httpMethod=DELETE (cancel an override). The overrides of the day are
read back from GET timeLimit (r[1][2]: [id, createdMs, code, device, ..., author at [8], ...]); a write
is confirmed by its own record there, never by the « locked » state derived from appliedTimeLimits
(a bedtime hides the phone's real state, incident of 2026-11-28). The runtime decides when to write
(equipment rule, ENFORCE); this module never writes on its own. The other POST goes to the LOGIN
SERVICE on the LAN (/api/auth/start, which opens its own Chromium for the parent to sign in).
No HTTP redirect is ever followed (cookies and keys would go along with it). Cookies and the
service key are never logged, journaled, saved or sent to the page.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, tzinfo
from typing import Any, Callable
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

GOOGLE_BASE = "https://kidsmanagement-pa.clients6.google.com/kidsmanagement/v1"
ORIGIN = "https://familylink.google.com"
# X-Goog-Api-Key: public key of the Family Link web app (sent by every browser that opens
# familylink.google.com), given by FAMILYLINK_GOOGLE_API_KEY; not written in this repository.
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/120.0.0.0 Safari/537.36")
TIMEOUT_S = 20
POLL_S = 300          # background reading every 5 min
ON_DEMAND_S = 120     # page open: one more reading at most every 2 min
FORCE_MIN_S = 30      # « Actualiser » from the settings: at most every 30 s
DEVICES_S = 3600      # children and devices (heavy appsandusage answer): every hour, or when asked
REFUSED_STEPS_S = (300, 900, 3600)   # Google refusing (403, 429): next try after 5, 15, then 60 min
NOVNC_PORT = 6080     # noVNC of the login service: the parent signs in to Google there
AUTH_MAX_S = 600      # a sign-in started from the page is followed 10 min at most
FRESH_S = 2 * POLL_S + 60   # an older reading is shown as outdated

# lock override codes at [0][2] of a device block (HAFamilyLink analysis, § 2.4)
LOCK_CODES = (1, 7)          # locked by a parent (7: the always-allowed apps stay reachable)
UNLOCK_CODES = (3, 4)        # unlocked by a parent until the next scheduled change
BONUS_CODES = (6, 10)        # extra time (10: Android, seconds at [13][0][0]; 6: ChromeOS, ms at [10][0])
# policy ids of bedtime and school time (HAFamilyLink analysis, § 2.3.2, prefixes of known constants)
BEDTIME_POLICY, SCHOOL_POLICY = "487088e7", "579e5e01"
# writes (timeLimitOverrides:batchCreate action codes, HAFamilyLink analysis)
ACTION_LOCK, ACTION_UNLOCK, ACTION_BONUS = 1, 4, 10
BONUS_MIN_S, BONUS_MAX_S = 60, 24 * 3600      # a bonus of 1 min to 24 h (HAFamilyLink: 1 to 1440 min)
# The only Google paths a POST may reach (below GOOGLE_BASE), with the only query each one takes.
_GID = r"[A-Za-z0-9_-]{1,128}"
WRITE_PATHS = ((re.compile(rf"^/people/{_GID}/timeLimitOverrides:batchCreate$"), ""),
               (re.compile(rf"^/people/{_GID}/timeLimitOverride/{_GID}$"), "$httpMethod=DELETE"))
_GOOGLE = urllib.parse.urlsplit(GOOGLE_BASE)


def is_google(url: str) -> bool:
    return urllib.parse.urlsplit(url).hostname == _GOOGLE.hostname


def google_write_allowed(url: str) -> bool:
    """True only for a POST target of WRITE_PATHS: https, Google's host, the kidsmanagement base,
    a whitelisted path and exactly its query (nothing else, no fragment, no user, no port)."""
    u = urllib.parse.urlsplit(url)
    if (u.scheme != "https" or u.netloc != _GOOGLE.netloc or u.fragment
            or not u.path.startswith(_GOOGLE.path + "/")):
        return False
    path = u.path[len(_GOOGLE.path):]
    return any(rx.match(path) and u.query == query for rx, query in WRITE_PATHS)


class FamilyLinkError(Exception):
    """Family Link unreachable or answering something unexpected."""


class SessionExpired(FamilyLinkError):
    """The Google session is gone (HTTP 401/403, or no session in the login service): sign in again."""


Fetch = Callable[..., tuple[int, bytes]]     # (url, headers, timeout, method="GET") -> (status, body)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx is returned as is (an HTTPError), never followed: urllib would copy Cookie,
    Authorization and X-API-Key to the new address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_get(url: str, headers: dict[str, str], timeout: float, method: str = "GET",
             data: bytes | None = None) -> tuple[int, bytes]:
    """The only transport of this module, without redirects. GET everywhere. POST only for
    /api/auth/start of the login service (no body) and, at Google, for the paths of WRITE_PATHS
    (google_write_allowed, checked here again): any other POST is refused before it leaves."""
    if method not in ("GET", "POST"):
        raise ValueError(method)
    if method == "GET" and data is not None:
        raise ValueError("GET sans corps")
    if method == "POST" and is_google(url) and not google_write_allowed(url):
        raise ValueError("écriture Google hors liste blanche")
    if method == "POST" and not is_google(url) and data:
        raise ValueError("service de connexion : POST sans corps")
    req = urllib.request.Request(url, headers=headers, method=method,
                                 data=(data or b"") if method == "POST" else None)
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", None) or e.__class__.__name__
        raise FamilyLinkError(f"injoignable ({reason})") from None


def _domain_rank(domain: str) -> int:
    d = (domain or "").lower().lstrip(".")
    return 0 if d == "google.com" else 2 if d.startswith(("google.com.", "google.co.")) else 1


def pick_cookies(cookies: list[dict[str, Any]]) -> dict[str, str]:
    """name -> value, the .google.com cookie first when a name exists for several domains."""
    jar: dict[str, str] = {}
    rank: dict[str, int] = {}
    for c in cookies or []:
        if not isinstance(c, dict):
            continue
        name, value = c.get("name"), c.get("value")
        if not isinstance(name, str) or not isinstance(value, str) or not name or not value:
            continue
        r = _domain_rank(c.get("domain", ""))
        if name not in jar or r < rank[name]:
            jar[name], rank[name] = value.strip('"'), r
    return jar


def sapisidhash(sapisid: str, ts: int, origin: str = ORIGIN) -> str:
    return f"{ts}_{hashlib.sha1(f'{ts} {sapisid} {origin}'.encode()).hexdigest()}"


def fingerprint(jar: dict[str, str]) -> str:
    """Identifies a Google session without keeping it (detects a new sign-in)."""
    return hashlib.sha256(jar.get("SAPISID", "").encode()).hexdigest()[:16]


class GoogleRefused(FamilyLinkError):
    """Google refuses the call without ending the session (HTTP 403, 429): tried again later."""


class FamilyLinkClient:
    def __init__(self, service_url: str, service_key: str, google_key: str, fetch: Fetch = http_get,
                 clock: Callable[[], float] = time.time, timeout: float = TIMEOUT_S) -> None:
        self.service_url = service_url.rstrip("/")
        self._key, self._gkey = service_key, google_key
        self._fetch, self._clock, self._timeout = fetch, clock, timeout

    # -- login service (LAN) --------------------------------------------------
    def _service(self, path: str, method: str = "GET", key: bool = True) -> Any:
        status, body = self._fetch(f"{self.service_url}{path}", {"X-API-Key": self._key} if key else {},
                                   self._timeout, method=method)
        if 300 <= status < 400:
            raise FamilyLinkError(f"service de connexion : redirection refusée (HTTP {status})")
        if status in (401, 403):
            raise FamilyLinkError("clé d'API refusée par le service de connexion")
        if status != 200:
            raise FamilyLinkError(f"service de connexion : HTTP {status}")
        try:
            return json.loads(body)
        except ValueError:
            raise FamilyLinkError("service de connexion : réponse illisible") from None

    def start_auth(self) -> str:
        """POST /api/auth/start (login service only): opens its Chromium on the Google sign-in;
        returns the session id. The key stays on the server, the page only opens noVNC."""
        sid = self._service("/api/auth/start", method="POST").get("session_id")
        if not isinstance(sid, str) or not sid:
            raise FamilyLinkError("service de connexion : session de connexion non créée")
        return sid

    def auth_status(self, session_id: str) -> dict[str, Any]:
        st = self._service(f"/api/auth/status/{urllib.parse.quote(session_id, safe='')}")
        return {"status": st.get("status"), "error": st.get("error"), "has_cookies": bool(st.get("has_cookies"))}

    def cookies_exist(self) -> bool:
        return bool(self._service("/api/cookies/check", key=False).get("exists"))

    def novnc_url(self) -> str:
        """noVNC of the login service, same host. Always http: the service's noVNC (websockify on
        6080) serves plain http, even when the service itself is put behind https (limit, see README)."""
        host = urllib.parse.urlsplit(self.service_url).hostname or ""
        if ":" in host:
            host = f"[{host}]"                        # IPv6 literal
        return f"http://{host}:{NOVNC_PORT}/vnc.html?autoconnect=true"

    def cookie_jar(self) -> dict[str, str]:
        status, body = self._fetch(f"{self.service_url}/api/cookies", {"X-API-Key": self._key}, self._timeout)
        if 300 <= status < 400:
            raise FamilyLinkError(f"service de connexion : redirection refusée (HTTP {status})")
        if status in (401, 403):
            raise FamilyLinkError("clé d'API refusée par le service de connexion")
        if status == 404:
            raise SessionExpired("aucune session Google dans le service de connexion")
        if status != 200:
            raise FamilyLinkError(f"service de connexion : HTTP {status}")
        try:
            data = json.loads(body)
        except ValueError:
            raise FamilyLinkError("service de connexion : réponse illisible") from None
        jar = pick_cookies(data.get("cookies") if isinstance(data, dict) else data)
        if not jar.get("SAPISID"):
            raise SessionExpired("aucune session Google dans le service de connexion")
        return jar

    # -- Google -----------------------------------------------------------------
    def _headers(self, jar: dict[str, str], protobuf: bool) -> dict[str, str]:
        return {
            "Authorization": f"SAPISIDHASH {sapisidhash(jar['SAPISID'], int(self._clock()))}",
            "X-Goog-Api-Key": self._gkey, "X-Goog-AuthUser": "0", "Origin": ORIGIN,
            "Content-Type": "application/json+protobuf" if protobuf else "application/json",
            "Cookie": "; ".join(f"{k}={v}" for k, v in jar.items()), "User-Agent": USER_AGENT,
        }

    @staticmethod
    def _check(status: int) -> None:
        if status == 401 or 300 <= status < 400:      # 3xx: sent to the Google sign-in page
            raise SessionExpired(f"session Google expirée (HTTP {status}), à refaire")
        if status in (403, 429):                      # refused, the session may be fine (HAFamilyLink: 401 only)
            raise GoogleRefused(f"Google : accès refusé (HTTP {status})")
        if status != 200:
            raise FamilyLinkError(f"Google : HTTP {status}")

    def _get(self, jar: dict[str, str], path: str, params: list[tuple[str, str]] = (),
             protobuf: bool = False) -> Any:
        url = GOOGLE_BASE + path + ("?" + urllib.parse.urlencode(list(params)) if params else "")
        status, body = self._fetch(url, self._headers(jar, protobuf), self._timeout)   # GET, no redirect
        self._check(status)
        try:
            return json.loads(body)
        except ValueError:
            raise FamilyLinkError("Google : réponse illisible") from None

    def _post(self, jar: dict[str, str], path: str, body: Any = None, query: str = "") -> bytes:
        """POST to one of WRITE_PATHS only (checked here and by the transport), no redirect."""
        url = GOOGLE_BASE + path + (f"?{query}" if query else "")
        if not google_write_allowed(url):
            raise ValueError("écriture Google hors liste blanche")
        data = json.dumps(body).encode() if body is not None else b""
        status, resp = self._fetch(url, self._headers(jar, True), self._timeout, method="POST", data=data)
        self._check(status)
        return resp

    @staticmethod
    def override_body(child_id: str, device_id: str, action: int, seconds: int | None = None) -> list:
        """Body of timeLimitOverrides:batchCreate (application/json+protobuf, positional):
        lock / unlock = [null, child, [[null, null, action, device]], [1]]; Android bonus (10) =
        [null, child, [[null, null, 10, device, null x 9, [["<seconds>", 0]]]], [1]]."""
        if action in (ACTION_LOCK, ACTION_UNLOCK):
            item: list = [None, None, action, device_id]
        elif action == ACTION_BONUS:
            if isinstance(seconds, bool) or not isinstance(seconds, int) or not BONUS_MIN_S <= seconds <= BONUS_MAX_S:
                raise ValueError("bonus Family Link : de 60 s à 24 h")
            item = [None, None, ACTION_BONUS, device_id] + [None] * 9 + [[[str(seconds), 0]]]
        else:
            raise ValueError(f"action Family Link inconnue : {action}")
        return [None, child_id, [item], [1]]

    def override(self, jar: dict[str, str], child_id: str, device_id: str, action: int,
                 seconds: int | None = None) -> str | None:
        """Lock (1), unlock (4) or bonus (10, seconds) on one device; returns the id Google gives
        the new override (needed to cancel a bonus), None when the answer does not show it."""
        for v in (child_id, device_id):
            if not isinstance(v, str) or not re.fullmatch(_GID, v):
                raise ValueError("identifiant Family Link invalide")
        body = self.override_body(child_id, device_id, action, seconds)
        resp = self._post(jar, f"/people/{child_id}/timeLimitOverrides:batchCreate", body)
        return find_override_id(resp, action, device_id)

    def cancel_override(self, jar: dict[str, str], child_id: str, override_id: str) -> bool:
        """Cancels an override (bonus): POST ...timeLimitOverride/{id}?$httpMethod=DELETE, no body.
        False when Google no longer knows it (404: already over or cancelled)."""
        for v in (child_id, override_id):
            if not isinstance(v, str) or not re.fullmatch(_GID, v):
                raise ValueError("identifiant Family Link invalide")
        try:
            self._post(jar, f"/people/{child_id}/timeLimitOverride/{override_id}", None, "$httpMethod=DELETE")
        except FamilyLinkError as e:
            if str(e) == "Google : HTTP 404":
                return False
            raise
        return True

    def members(self, jar: dict[str, str]) -> Any:
        return self._get(jar, "/families/mine/members")

    def apps_and_usage(self, jar: dict[str, str], child_id: str) -> Any:
        return self._get(jar, f"/people/{urllib.parse.quote(child_id, safe='')}/appsandusage",
                         [("capabilities", "CAPABILITY_APP_USAGE_SESSION"),
                          ("capabilities", "CAPABILITY_SUPERVISION_CAPABILITIES")])

    def applied_time_limits(self, jar: dict[str, str], child_id: str) -> Any:
        return self._get(jar, f"/people/{urllib.parse.quote(child_id, safe='')}/appliedTimeLimits",
                         [("capabilities", "TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME")], protobuf=True)

    def time_limit(self, jar: dict[str, str], child_id: str) -> Any:
        """GET timeLimit: the weekly rules and the list of the day's overrides (HAFamilyLink analysis)."""
        return self._get(jar, f"/people/{urllib.parse.quote(child_id, safe='')}/timeLimit",
                         [("capabilities", "TIME_LIMIT_CLIENT_CAPABILITY_SCHOOLTIME"),
                          ("timeLimitKey.type", "SUPERVISED_DEVICES")], protobuf=True)


# -- parsing (pure functions) ---------------------------------------------------
def find_override_id(resp: bytes, action: int, device_id: str) -> str | None:
    """Id of the override just created, from the batchCreate answer: only the record
    [id, createdMs, action, device, ...] (HAFamilyLink analysis); None otherwise (no guess)."""
    try:
        data = json.loads(resp or b"null")
    except ValueError:
        data = None
    stack = [data]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            if (len(x) > 3 and isinstance(x[0], str) and x[0] and x[2] == action and x[3] == device_id
                    and re.fullmatch(_GID, x[0])):
                return x[0]
            stack.extend(x)
        elif isinstance(x, dict):
            stack.extend(x.values())
    return None


def _record(item: Any, device_id: str) -> dict[str, Any] | None:
    """One override record of a device: {"id", "ts" (s), "code", "by", "end" (bonus end, s)}."""
    if not (isinstance(item, list) and len(item) > 3 and isinstance(item[0], str) and item[0]
            and isinstance(item[2], int) and not isinstance(item[2], bool) and item[3] == device_id):
        return None
    created = _int(item[1])
    if created is None:
        return None
    end = None
    if item[2] == 10 and len(item) > 13 and isinstance(item[13], list) and item[13] \
            and isinstance(item[13][0], list) and item[13][0]:
        secs = _int(item[13][0][0])
        end = created / 1000 + secs if secs is not None else None
    elif item[2] == 6 and len(item) > 10 and isinstance(item[10], list) and item[10]:
        msd = _int(item[10][0])
        end = (created + msd) / 1000 if msd is not None else None
    if end is None and item[2] in BONUS_CODES and len(item) > 9 and (_int(item[9]) or 0) > created:
        end = _int(item[9]) / 1000                  # end time given as is (layout seen on some records)
    return {"id": item[0], "ts": created / 1000, "code": item[2],
            "by": item[8] if len(item) > 8 and isinstance(item[8], str) and item[8] else None, "end": end}


def parse_overrides(data: Any, device_id: str) -> list[dict[str, Any]]:
    """Overrides of the day for one device, oldest first, from GET timeLimit: the lists of r[1]
    (the override block is r[1][2]; HAFamilyLink scans every list of r[1] the same way). Bedtime
    and school time overrides (type 9, no device) are left out."""
    if not isinstance(data, list) or len(data) < 2 or not isinstance(data[1], list):
        raise FamilyLinkError("Google : liste des overrides illisible")
    out, seen = [], set()
    for element in data[1]:
        if isinstance(element, list):
            for item in element:
                r = _record(item, device_id)
                if r and r["id"] not in seen:
                    seen.add(r["id"])
                    out.append(r)
    return sorted(out, key=lambda r: r["ts"])


def parse_members(data: Any) -> dict[str, Any]:
    """{"account": {"id", "email", "role"} of the signed-in parent, "children": [{"id", "name"}]}."""
    if not isinstance(data, dict) or not isinstance(data.get("members"), list):
        raise FamilyLinkError("Google : liste de la famille illisible")
    me = data.get("myUserId")
    account, children = None, []
    for m in data["members"]:
        if not isinstance(m, dict) or not isinstance(m.get("userId"), str):
            continue
        prof = m.get("profile") or {}
        if m["userId"] == me:
            account = {"id": me, "email": prof.get("email"), "role": m.get("role")}
        if (m.get("memberSupervisionInfo") or {}).get("isSupervisedMember"):
            children.append({"id": m["userId"],
                             "name": prof.get("givenName") or prof.get("displayName") or "enfant"})
    return {"account": account, "children": children}


def parse_devices(data: Any) -> list[dict[str, Any]]:
    """Supervised devices of a child (appsandusage deviceInfo): id, name, model, last activity."""
    out = []
    for d in (data.get("deviceInfo") if isinstance(data, dict) else None) or []:
        if not isinstance(d, dict) or not isinstance(d.get("deviceId"), str):
            continue
        di = d.get("displayInfo") or {}
        caps = (d.get("capabilityInfo") or {}).get("capabilities") or []
        last = di.get("lastActivityTimeMillis")
        out.append({"id": d["deviceId"],
                    "name": di.get("friendlyName") or di.get("defaultFriendlyName") or di.get("model") or "appareil",
                    "model": di.get("model") or None,
                    "last_activity_ts": int(last) / 1000 if str(last or "").isdigit() else None,
                    "time_limits": "capabilityBedtime" in caps or "capabilityLockWithDeadline" in caps})
    return out


def _int(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.isdigit():
        return int(v)
    return None


def _is_window(row: Any) -> bool:
    return (isinstance(row, list) and len(row) == 8 and isinstance(row[0], str) and isinstance(row[1], int)
            and isinstance(row[2], int) and all(isinstance(row[i], list) and len(row[i]) == 2
                                                 and all(isinstance(x, int) for x in row[i]) for i in (3, 4)))


def _windows(block: list) -> tuple[list[list], dict[str, int]]:
    """Window rows of a device block (flat ones and those of the typed section) and the type
    Google gives each key in the typed section ([[row], _, 1 = bedtime | 2 = school time])."""
    rows, typed = [], {}
    for item in block:
        if _is_window(item):
            rows.append(item)
        elif isinstance(item, list):
            for t in item:
                if (isinstance(t, list) and len(t) == 3 and _is_window(t[0]) and t[2] in (1, 2)):
                    typed[t[0][0]] = t[2]
                    rows.append(t[0])
    return rows, typed


def _kind(row: list, typed: dict[str, int]) -> str:
    if row[0] in typed:
        return "bedtime" if typed[row[0]] == 1 else "school"
    policy = row[7] if isinstance(row[7], str) else ""
    if policy.startswith(BEDTIME_POLICY):
        return "bedtime"
    if policy.startswith(SCHOOL_POLICY):
        return "school"
    if row[0].startswith("CAEQ"):                 # CAEQ = bedtime family; CAMQ is ambiguous (newer accounts
        return "bedtime"                          # key bedtime slots CAMQ, seen on ours): hours decide
    (sh, sm), (eh, em) = row[3], row[4]
    return "bedtime" if (eh, em) < (sh, sm) or sh >= 18 else "school"


def _label(row: list) -> str:
    (sh, sm), (eh, em) = row[3], row[4]
    return f"{sh:02d}:{sm:02d}-{eh:02d}:{em:02d}"


def _window_now(rows: list[list], now: datetime) -> tuple[bool, str | None]:
    """(running now, label of today's window) from the enabled rows of one kind. A window is keyed
    by the day it starts: this morning belongs to yesterday's row when Google lists it; otherwise
    (most answers list only today's rows) today's row stands for it (approximation)."""
    today, yesterday = now.isoweekday(), (now.isoweekday() - 2) % 7 + 1
    cur = (now.hour, now.minute)
    t = [r for r in rows if r[1] == today]
    y = [r for r in rows if r[1] == yesterday]
    running = False
    for r in t:
        start, end = tuple(r[3]), tuple(r[4])
        if end < start:
            running |= cur >= start or (not y and cur < end)
        else:
            running |= start <= cur < end
    for r in y:
        start, end = tuple(r[3]), tuple(r[4])
        running |= end < start and cur < end
    return running, (_label(t[0]) if t else None)


def parse_applied(data: Any, now: datetime) -> dict[str, dict[str, Any]]:
    """State applied today, per device id, from appliedTimeLimits (HAFamilyLink analysis, § 2):
    locked or not (with the reason), screen time used and left, daily limit, extra time, bedtime
    and school time windows. « locked » is derived from these, the way the device applies them."""
    if not isinstance(data, list) or len(data) < 2 or not isinstance(data[1], list):
        raise FamilyLinkError("Google : état des appareils illisible")
    today, now_ts = now.isoweekday(), now.timestamp()
    out: dict[str, dict[str, Any]] = {}
    for block in data[1]:
        if not isinstance(block, list) or len(block) < 26:
            continue
        ov = block[0] if isinstance(block[0], list) else None
        dev = block[25] if isinstance(block[25], str) and block[25] else (
            ov[3] if ov and len(ov) > 3 and isinstance(ov[3], str) else None)   # [25] names the block
        if not isinstance(dev, str) or not dev:
            continue
        code = ov[2] if ov and len(ov) > 2 and isinstance(ov[2], int) else None
        bonus_until = None
        if code in BONUS_CODES and ov:
            secs = None
            if code == 10 and len(ov) > 13 and isinstance(ov[13], list) and ov[13] and isinstance(ov[13][0], list) \
                    and ov[13][0]:
                secs = _int(ov[13][0][0])
            elif code == 6 and len(ov) > 10 and isinstance(ov[10], list) and ov[10]:
                ms = _int(ov[10][0])
                secs = ms // 1000 if ms is not None else None
            created = _int(ov[1]) if len(ov) > 1 else None
            if secs is not None and created is not None:
                bonus_until = created / 1000 + secs              # Google ends it at creation + duration
        bonus_left = (max(0, -(-int(bonus_until - now_ts) // 60)) if bonus_until and bonus_until > now_ts else 0)
        used_ms = _int(block[20])
        used = used_ms // 60000 if used_ms is not None else None
        limit, limit_on, prio = None, None, -1
        for idx, item in enumerate(block):
            if (isinstance(item, list) and len(item) == 6 and isinstance(item[0], str)
                    and _int(item[1]) == today and isinstance(item[2], int) and isinstance(item[3], int)):
                p = 2 if idx < 10 else 1                          # the row near the front is the effective one
                if p >= prio:
                    prio, limit, limit_on = p, item[3], idx < 10 and item[2] == 2
        rows, typed = _windows(block)
        by_kind: dict[str, dict[str, list]] = {"bedtime": {}, "school": {}}
        for row in rows:
            if row[2] == 2:                                       # 2 = on, 1 = off
                by_kind[_kind(row, typed)].setdefault(row[0] + str(row[1]), row)   # flat + typed copies
        win = {k: _window_now(list(v.values()), now) for k, v in by_kind.items()}
        # A daily limit of 0 min with the flag on counts as « blocked all day » (as HAFamilyLink's code
        # does; its notes say « on if minutes > 0 »). Our account uses 0 min plus bonuses (2026-11-28).
        remaining = bonus_left if bonus_left else (max(0, limit - (used or 0)) if limit_on else None)
        if code in LOCK_CODES:
            locked, why = True, "verrouillé par un parent"
        elif code in UNLOCK_CODES:
            locked, why = False, "déverrouillé par un parent"
        elif bonus_left:
            locked, why = False, "temps bonus"
        elif win["bedtime"][0]:
            locked, why = True, "heure du coucher"
        elif win["school"][0]:
            locked, why = True, "temps scolaire"
        elif limit_on and remaining == 0:
            locked, why = True, "temps d'écran épuisé"
        else:
            locked, why = False, None
        oid = ov[0] if ov and isinstance(ov[0], str) and ov[0] else None
        by = ov[8] if ov and len(ov) > 8 and isinstance(ov[8], str) and ov[8] else None
        out[dev] = {"locked": locked, "reason": why, "override": code, "used_min": used,
                    "override_id": oid, "override_by": by,       # who posted the override (parent id)
                    "remaining_min": remaining, "daily_limit_min": limit if limit_on else None,
                    "bonus_until": bonus_until if bonus_left else None,
                    "bedtime_active": win["bedtime"][0], "bedtime": win["bedtime"][1],
                    "school_active": win["school"][0], "school": win["school"][1]}
    return out


# -- background reader -----------------------------------------------------------
class FamilyLinkManager:
    """Reads Family Link every POLL_S (and when the page asks, at most every ON_DEMAND_S), keeps
    the last reading in memory. A refused session (401) gives the state « expired »: Google is then
    not called again (neither read nor written) until the login service holds another session
    (new sign-in) or the settings change; only the local service is asked, at the normal pace. A
    refusal that may not end the session (403, 429) waits 5, 15, then 60 min. Writes (write,
    cancel) are made only when the runtime asks (equipment rule, ENFORCE=on)."""

    def __init__(self, timezone: str = "Europe/Paris", fetch: Fetch = http_get,
                 clock: Callable[[], float] = time.time, start_thread: bool = True) -> None:
        self.tz: tzinfo = ZoneInfo(timezone)
        self._fetch, self._clock, self._threaded = fetch, clock, start_thread
        self._lock = threading.Lock()          # state
        self._read_lock = threading.Lock()     # one reading at a time
        self._wake, self._stop = threading.Event(), threading.Event()
        self._thread: threading.Thread | None = None
        self._client: FamilyLinkClient | None = None
        self._cfg: tuple[str, str, str] | None = None
        self._gen = 0                          # bumped by apply(): a reading of an older setup is dropped
        self._missing: str | None = None       # what is missing to read (shown in Réglages)
        self._full = True
        self.on_event: Callable[[str, str], None] | None = None
        self._reset()

    def _reset(self) -> None:
        self.state = "unconfigured" if self._client is None else "never"   # never | ok | expired | error
        self.error: str | None = self._missing
        self.last_ok_ts: float | None = None
        self.last_try_ts: float = 0.0
        self.account: dict[str, Any] | None = None
        self.children: list[dict[str, Any]] = []        # [{"id", "name", "devices": [...]}]
        self.applied: dict[str, dict[str, Any]] = {}    # device id -> state (with "child_id")
        self._devices_ts = 0.0
        self._dead_fp: str | None = None
        self._refused = 0                               # Google refusals in a row (403/429)
        self._retry_at = 0.0
        self._auth: dict[str, Any] | None = None        # login started from the page: {"id", "ts"}

    # -- configuration -------------------------------------------------------------
    @property
    def configured(self) -> bool:
        return self._client is not None

    @property
    def missing(self) -> str | None:
        """What is missing to read Family Link (exact message for the settings), None when set up."""
        return self._missing

    def _auth_expired(self) -> bool:
        """Under _lock: drops a sign-in followed for more than AUTH_MAX_S (service gone silent...)."""
        if self._auth and self._clock() - self._auth["ts"] > AUTH_MAX_S:
            self._auth = None
            return True
        return False

    def apply(self, service_url: str | None, service_key: str | None, google_key: str | None = None) -> None:
        cfg = (service_url or "", service_key or "", google_key or "")
        with self._lock:
            if cfg == self._cfg:
                return
            self._cfg = cfg
            self._gen += 1
            self._missing = (None if all(cfg) else
                             "adresse du service et clé d'API à renseigner" if not (cfg[0] and cfg[1]) else
                             "clé Google de l'appli web Family Link absente (FAMILYLINK_GOOGLE_API_KEY dans le "
                             ".env de la stack) : lecture désactivée")
            self._client = (FamilyLinkClient(cfg[0], cfg[1], cfg[2], self._fetch, self._clock)
                            if all(cfg) else None)
            self._reset()
            self._full = True
        if self._client is not None and self._threaded and self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="familylink", daemon=True)
            self._thread.start()
        self._wake.set()

    def shutdown(self) -> None:
        self._stop.set()
        self._wake.set()

    # -- sign-in (login service; the key never goes to the browser) --------------------
    def start_auth(self) -> dict[str, Any]:
        """Asks the login service to open the Google sign-in (POST /api/auth/start, server side)
        and gives back the noVNC address where the parent signs in."""
        client = self._client
        if client is None:
            raise ValueError(f"Family Link : {self._missing}")
        sid = client.start_auth()
        with self._lock:
            self._auth = {"id": sid, "ts": self._clock()}
        self._event("info", "Family Link : connexion Google lancée dans le service de connexion")
        return {"novnc_url": client.novnc_url()}

    def auth_status(self) -> dict[str, Any]:
        """Progress of the sign-in started from the page (status from the service) and whether the
        service holds a Google session (/api/cookies/check). A finished sign-in: read again at once."""
        client = self._client
        if client is None:
            return {"login": None, "cookies_exist": None, "error": self._missing}
        out: dict[str, Any] = {"login": None, "cookies_exist": None, "error": None}
        with self._lock:
            if self._auth_expired():
                out["login"] = {"status": "timeout", "error": None, "has_cookies": False}
        try:
            if self._auth:
                out["login"] = client.auth_status(self._auth["id"])
                if out["login"]["status"] in ("completed", "timeout", "error", "not_found"):
                    with self._lock:
                        self._auth = None
                    if out["login"]["status"] == "completed":
                        self._full = True
                        self._wake.set()
            out["cookies_exist"] = client.cookies_exist()
        except FamilyLinkError as e:
            out["error"] = str(e)
        return out

    # -- writes (asked by the runtime only) --------------------------------------------
    @property
    def account_id(self) -> str | None:
        """Google id of the signed-in parent account (to know which overrides pc-home posted)."""
        with self._lock:
            return (self.account or {}).get("id")

    def _writer(self) -> tuple[FamilyLinkClient, int, dict[str, str]]:
        with self._lock:
            client, gen, state, dead = self._client, self._gen, self.state, self._dead_fp
            waiting = self._refused and self._clock() < self._retry_at
        if client is None:
            raise FamilyLinkError(f"Family Link non configuré : {self._missing}")
        if state == "expired":
            raise SessionExpired("session Google expirée, à refaire")
        if waiting:                          # the refusal delay is shared by readings and writes
            raise GoogleRefused("Google : accès refusé, délai de nouvel essai en cours")
        jar = client.cookie_jar()
        if dead and fingerprint(jar) == dead:
            raise SessionExpired("session Google expirée, à refaire")
        return client, gen, jar

    def _session_over(self, gen: int, jar: dict[str, str], e: Exception) -> None:
        with self._lock:                     # same as a refused reading: Google is not called again
            if self._gen == gen:
                self._dead_fp = fingerprint(jar)
                self._set("expired", str(e))

    def _refusal(self, gen: int, e: Exception) -> None:
        """Under _lock: Google refused (403, 429): next call after 5, 15, then 60 min."""
        if self._gen == gen:
            self._refused += 1
            delay = REFUSED_STEPS_S[min(self._refused, len(REFUSED_STEPS_S)) - 1]
            self._retry_at = self._clock() + delay
            self._set("error", f"{e}, nouvel essai dans {delay // 60} min")

    def _call(self, fn: Callable[..., Any], *args: Any) -> Any:
        client, gen, jar = self._writer()
        try:
            out = fn(client, jar, *args)
        except SessionExpired as e:
            self._session_over(gen, jar, e)
            raise
        except GoogleRefused as e:
            with self._lock:
                self._refusal(gen, e)
            raise
        with self._lock:                     # a call that went through ends the refusal steps (M7)
            if self._gen == gen:
                self._refused, self._retry_at = 0, 0.0
        return out

    def write(self, child_id: str, device_id: str, action: int, seconds: int | None = None) -> str | None:
        """Lock (1), unlock (4) or bonus (10) one device; returns the new override id (or None)."""
        return self._call(lambda c, jar: c.override(jar, child_id, device_id, action, seconds))

    def cancel(self, child_id: str, override_id: str) -> bool:
        """Cancels an override (any author); False when Google no longer knows it."""
        return self._call(lambda c, jar: c.cancel_override(jar, child_id, override_id))

    def overrides(self, child_id: str, device_id: str) -> list[dict[str, Any]]:
        """The day's overrides of one device (GET timeLimit), oldest first."""
        return parse_overrides(self._call(lambda c, jar: c.time_limit(jar, child_id)), device_id)

    # -- readings ------------------------------------------------------------------
    def wanted(self) -> None:
        """The page is open: one more reading if the last attempt is older than ON_DEMAND_S."""
        if self._client is not None and self._clock() - self.last_try_ts >= ON_DEMAND_S:
            self._wake.set()

    def refresh(self) -> dict[str, Any]:
        """« Actualiser » (settings): full reading now, at most every FORCE_MIN_S (also past a
        Google refusal delay); returns the status, with "skipped" when nothing was read."""
        skipped = True
        if self._client is not None and self._clock() - self.last_try_ts >= FORCE_MIN_S:
            self.read(full=True, force=True)
            skipped = False
        return {**self.status(), "skipped": skipped}

    def _event(self, level: str, msg: str) -> None:
        if self.on_event:
            try:
                self.on_event(level, msg)
            except Exception:
                pass

    def _set(self, state: str, error: str | None) -> None:
        prev = (self.state, self.error)
        self.state, self.error = state, error
        if prev == (state, error):
            return                                                 # one journal line per change
        if state == "ok":
            self._event("ok", f"Family Link : lecture rétablie ({len(self.applied)} appareil(s))"
                        if prev[0] in ("expired", "error") else
                        f"Family Link : connecté, {len(self.children)} enfant(s), {len(self.applied)} appareil(s)")
        elif state == "expired":
            self._event("error", f"Family Link : {error} (Réglages → Family Link → Se connecter à Google)")
        else:
            self._event("error", f"Family Link : {error}")

    def read(self, full: bool = False, force: bool = False) -> None:
        with self._lock:
            client, gen = self._client, self._gen
        if client is None:
            return
        with self._read_lock:
            now = self._clock()
            if not force and self._refused and now < self._retry_at:
                return                                  # Google refused: wait (5, 15, 60 min)
            self.last_try_ts = now

            def done(fn) -> None:                       # state written only for the current setup
                with self._lock:
                    if self._gen == gen:
                        fn()
            try:
                jar = client.cookie_jar()
            except SessionExpired as e:
                done(lambda: self._set("expired", str(e)))
                return
            except FamilyLinkError as e:
                done(lambda: self._set("error", str(e)))
                return
            fp = fingerprint(jar)
            if self.state == "expired" and fp == self._dead_fp:
                return                                  # same refused session: Google is not called again
            account = None
            try:
                children = self.children
                if full or self._full or not children or now - self._devices_ts >= DEVICES_S:
                    fam = parse_members(client.members(jar))
                    children = [{**c, "devices": parse_devices(client.apps_and_usage(jar, c["id"]))}
                                for c in fam["children"]]
                    account = fam["account"]
                at = datetime.fromtimestamp(self._clock(), self.tz)
                applied: dict[str, dict[str, Any]] = {}
                for c in children:
                    for dev, st in parse_applied(client.applied_time_limits(jar, c["id"]), at).items():
                        applied[dev] = {**st, "child_id": c["id"]}
            except SessionExpired as e:
                def expired(e=e):
                    self._dead_fp = fp
                    self._set("expired", str(e))
                done(expired)
                return
            except GoogleRefused as e:
                done(lambda e=e: self._refusal(gen, e))
                return
            except FamilyLinkError as e:
                done(lambda: self._set("error", str(e)))
                return
            except Exception as e:                       # an unexpected layout: never stop the agent
                log.warning("familylink: reading failed: %s", e.__class__.__name__)
                done(lambda: self._set("error", f"réponse Google inattendue ({e.__class__.__name__})"))
                return

            def ok() -> None:
                if account is not None:
                    self.account = account
                    self._devices_ts, self._full = now, False
                self.children, self.applied = children, applied
                self.last_ok_ts, self._dead_fp, self._refused, self._retry_at = self._clock(), None, 0, 0.0
                self._set("ok", None)
            done(ok)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.read()
            except Exception as e:                       # never stop the thread
                log.warning("familylink: %s", e.__class__.__name__)
            self._wake.wait(POLL_S)
            self._wake.clear()

    # -- views (no secret) -------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"configured": self.configured, "state": self.state, "error": self.error,
                    "last_ok_ts": self.last_ok_ts, "last_try_ts": self.last_try_ts or None,
                    "login_running": self._auth is not None and not self._auth_expired(),
                    "account": dict(self.account) if self.account else None,
                    "children": [{"id": c["id"], "name": c["name"],
                                  "devices": [{**d, "rules": self._rules(d["id"])} for d in c.get("devices", [])]}
                                 for c in self.children]}

    def _rules(self, device_id: str) -> dict[str, Any] | None:
        """Under _lock: the Family Link rules still on today for a device (pc-home decides: daily
        limit, bedtime and school time should be off in the Family Link app), None if not read."""
        st = self.applied.get(device_id)
        if st is None:
            return None
        return {"daily_limit_min": st.get("daily_limit_min"), "bedtime": st.get("bedtime"),
                "school": st.get("school")}

    def device(self, child_id: str | None, device_id: str | None) -> dict[str, Any]:
        """What the card shows for one Family Link device (state read; the runtime adds the wanted one)."""
        with self._lock:
            if self._client is None:
                return {"configured": False, "healthy": False,
                        "error": f"Family Link non configuré : {self._missing} (Réglages → Family Link)"}
            now = self._clock()
            child = next((c for c in self.children if c["id"] == child_id), None)
            dev = next((d for d in (child or {}).get("devices", []) if d["id"] == device_id), None)
            st = self.applied.get(device_id or "")
            fresh = bool(self.last_ok_ts and now - self.last_ok_ts <= FRESH_S)
            err = ("session Google expirée, à refaire (Réglages → Family Link)" if self.state == "expired"
                   else self.error if self.state == "error"
                   else "lecture Family Link…" if self.state == "never"
                   else "appareil Family Link introuvable" if st is None or st.get("child_id") != child_id
                   else "état Family Link périmé" if not fresh else None)
            out = {"configured": True, "healthy": err is None, "error": err, "read_only": False,
                   "read_ts": self.last_ok_ts, "child_name": child["name"] if child else None,
                   "device_name": dev["name"] if dev else None,
                   "read": None if st is None or not fresh else "blocked" if st["locked"] else "allowed"}
            if st is not None:
                out.update({k: st.get(k) for k in ("locked", "reason", "used_min", "remaining_min", "daily_limit_min",
                                                   "bonus_until", "bedtime_active", "bedtime", "school_active",
                                                   "school", "override", "override_id", "override_by")})
                bu = st.get("bonus_until")
                if bu and st["reason"] == "temps bonus":
                    if now < bu:                         # count the bonus down between two readings
                        out["remaining_min"] = max(0, -(-int(bu - now) // 60))
                    else:                                # bonus over since the reading: state unknown
                        out.update(locked=None, read=None, remaining_min=0, bonus_until=None,
                                   reason="temps bonus terminé, relecture…")
                        # read again, but at the page's pace (2 min) and only while readings work:
                        # in error the normal pace and the refusal delays apply (no loop)
                        if self.state == "ok" and now - self.last_try_ts >= ON_DEMAND_S:
                            self._wake.set()
            return out
