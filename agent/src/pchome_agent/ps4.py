"""PlayStation parental control via the Sony Family ("PS Family" / ohana) cloud API.

Unlike the old local DDP approach (removed: it could only power the console off, only
for the owner account, and never reached the child's offline profile), this drives the
**child's PSN account play-time limit directly in Sony's cloud**, with the unofficial
`psnfamily` library. It needs a one-time `npsso` from the **Family Manager** account;
the token then refreshes on its own (~10-day rolling window), so it is entered once.

Enforcement is done by Sony (daily play-time limit + FORCE_LOGOUT when it is reached),
NOT by cutting the box Internet: the console must stay **online** for the limit to
reach it, so the PS4 no longer takes part in the box Internet rule. Requirement: the
child must play **signed in to this PSN account, online** (offline / local-profile play
is outside any remote control — same wall as every other lever).

Since 0.21 the PS4 is an equipment (equipment.py): the agent computes allowed / blocked from
its planning and timer and writes it here only when it changes (set_allowed):
 - blocked : daily limit 0 + FORCE_LOGOUT -> no play (and today's allowance cleared at once)
 - allowed : daily limit UNLOCK_MIN (default 4 h) + FORCE_LOGOUT
The « +N » is the equipment's timer (clock time): allowed until its end, then blocked.

The service runs in a thread. A poll loop refreshes the token and reads today's usage for
the page and for the agent, which re-asserts « blocked » when the limit read is no longer 0
(a change made elsewhere, the Sony app or a child with the phone, is reverted within one
cycle). The cost: the parent drives everything from pc-home, not the Sony app.
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from typing import Any, Callable

log = logging.getLogger(__name__)

DEFAULT_UNLOCK_MIN = 240               # allowed = 4 h / day
ENFORCE_EVERY_S = 900                  # read usage every 15 min (background)
DISPLAY_FRESH_S = 60                   # when the page asks and the view is older, refresh now
WAITING = ("sending",)
LIMIT_QUANTUM_MIN = 15                 # Sony quantises daily limits to 15 min


class PS4Error(Exception):
    pass


class PS4Busy(PS4Error):
    """A command is still being sent."""


class PS4NeedReconnect(PS4Error):
    """The stored token expired/was revoked: a fresh npsso is required."""


# -- pure helpers (no network, unit-tested) ---------------------------------
def iso_to_min(dur: str | None) -> int | None:
    """ISO-8601 duration -> whole minutes. 'P0D'/'PT0S'->0, 'PT4H'->240, 'P1D'->1440."""
    if not dur or not isinstance(dur, str):
        return None
    if dur in ("P0D", "PT0S"):
        return 0
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", dur)
    if not m:
        return None
    days, hours, mins, secs = (int(x) if x else 0 for x in m.groups())
    return days * 1440 + hours * 60 + mins + secs // 60


def target_daily_min(mode: str | None, unlock_min: int) -> int | None:
    """Daily limit (minutes) the agent wants for a mode, or None to leave it alone."""
    if mode == "blocked":
        return 0
    if mode in ("unlocked", "extra"):
        return unlock_min
    return None                        # no choice yet -> don't touch Sony


def same_limit(a: int | None, b: int | None) -> bool:
    """True if two minute limits are equal up to Sony's 15-min quantisation."""
    if a is None or b is None:
        return a == b
    return abs(a - b) < LIMIT_QUANTUM_MIN


def snapshot(playtime: Any, child: Any | None) -> dict[str, Any] | None:
    """Plain dict for the page from a psnfamily Playtime (+ the FamilyMember)."""
    if playtime is None:
        return None
    limits = getattr(playtime, "limits", None) or []
    usages = getattr(playtime, "usages", None) or []
    limit_min = iso_to_min(getattr(limits[0], "duration", None)) if limits else None
    used_min = iso_to_min(getattr(usages[0], "duration", None)) if usages else 0
    remaining = None if limit_min is None else max(0, limit_min - (used_min or 0))
    i = getattr(child, "identity", None)
    return {
        "name": (getattr(i, "display_name", None) or getattr(i, "online_id", None)) if i else None,
        "online_id": getattr(i, "online_id", None) if i else None,
        "limit_min": limit_min,
        "used_min": used_min or 0,
        "remaining_min": remaining,
        "on_limit": getattr(playtime, "on_limit_reached", None),
    }


class PS4Service:
    """Keeps a fresh view of one child's play-time and applies the page's choices."""

    def __init__(self, member_id: str, account_id: str, display_name: str = "",
                 online_id: str = "", unlock_min: int = DEFAULT_UNLOCK_MIN,
                 timezone: str = "Europe/Paris", refresh_s: float = ENFORCE_EVERY_S,
                 tokens_get: Callable[[], dict | None] | None = None,
                 tokens_set: Callable[[dict | None], None] | None = None,
                 on_event: Callable[[str, str], None] | None = None) -> None:
        self._member_id = member_id
        self._account_id = account_id
        self._name = display_name or online_id or "PSN"
        self._online_id = online_id
        self._unlock_min = max(0, int(unlock_min))
        self._tz = timezone
        self._refresh_s = refresh_s
        self._tokens_get = tokens_get or (lambda: None)
        self._tokens_set = tokens_set or (lambda t: None)
        self._event = on_event or (lambda level, msg: None)
        self._lock = threading.Lock()
        self._op_lock = threading.Lock()      # one Sony call at a time
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="ps4", daemon=True)
        self._state: dict[str, Any] | None = None
        self.last_ok_ts: float | None = None
        self.last_error: str | None = None
        self.needs_reconnect = False
        self.command: dict[str, Any] | None = None
        self._last_fail: tuple[str, str | None] | None = None   # (label, error): one journal line per error

    # lifecycle ----------------------------------------------------------
    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    # page side ----------------------------------------------------------
    def refresh(self) -> None:
        """Read Sony now (non-blocking)."""
        self._wake.set()

    def status(self, wake: bool = True) -> dict[str, Any]:
        # If the page asks and the cached view is stale, wake the loop to refresh now
        # (non-blocking: the next poll of /api/ps4, ~10 s later, carries fresh data).
        # The agent's own sync reads with wake=False: Sony is then read every 15 min only.
        if wake and (self.last_ok_ts is None or time.time() - self.last_ok_ts > DISPLAY_FRESH_S):
            self._wake.set()
        with self._lock:
            child = dict(self._state) if self._state else {
                "name": self._name, "online_id": self._online_id,
                "limit_min": None, "used_min": 0, "remaining_min": None, "on_limit": None}
            # « jouable jusqu'à » : fin estimée du temps du jour, à partir du dernier relevé.
            playable_until = None
            rem, lim = child.get("remaining_min"), child.get("limit_min")
            if lim not in (None, 0) and rem and rem > 0:
                playable_until = (self.last_ok_ts or time.time()) + rem * 60
            return {
                "configured": True,
                "connected": True,
                "needs_reconnect": self.needs_reconnect,
                "child": child,
                "playable_until": playable_until,
                "unlock_min": self._unlock_min,
                "last_ok_ts": self.last_ok_ts,
                "last_error": self.last_error,
                "command": dict(self.command) if self.command else None,
            }

    @property
    def waiting(self) -> bool:
        with self._lock:
            return bool(self.command and self.command["status"] in WAITING)

    def _begin(self, label: str) -> None:
        with self._lock:
            c = self.command
            if c and c["status"] in WAITING:
                raise PS4Busy(f"« {c['label']} » est encore en cours d'envoi : réessayer dans un instant")
            if self._last_fail and self._last_fail[0] == label:      # same command retried after a refusal
                log.info("ps4: « %s » sent again", label)
            else:
                self._event("info", f"« {label} » : envoi à PSN")
            self.command = {"label": label, "status": "sending",
                            "sent_ts": time.time(), "done_ts": None, "error": None}

    def _end(self, ok: bool, error: str | None = None) -> None:
        with self._lock:
            if not self.command:
                return
            label = self.command["label"]
            if ok:
                self.command.update(status="done", done_ts=time.time())
                self._last_fail = None
                self._event("ok", f"« {label} » appliqué sur PSN")
            else:
                self.command.update(status="failed", error=error, done_ts=time.time())
                if self._last_fail == (label, error):
                    log.warning("ps4: « %s » failed again: %s", label, error)
                else:
                    self._event("error", f"« {label} » en échec : {error}")
                self._last_fail = (label, error)

    def cancel_wait(self) -> dict[str, Any]:
        with self._lock:
            c = self.command
            if c and c["status"] in WAITING:
                c.update(status="abandoned", done_ts=time.time())
        return self.status()

    # commands -----------------------------------------------------------
    def set_limit(self, minutes: int | None, today_min: int | None = None) -> dict[str, Any]:
        """0 = blocked (daily 0 + today cleared), None = unlocked (daily UNLOCK_MIN; with today_min,
        today's override set to it, else cleared)."""
        if minutes == 0:
            self._begin("Bloquer")
            try:
                self._run(lambda c, m: self._apply_block(c, m))
            except PS4Error as e:
                self._end(False, str(e)); raise
        elif minutes is None:
            self._begin("Débloquer")
            try:
                self._run(lambda c, m: self._apply_unlock(c, m, today_min))
            except PS4Error as e:
                self._end(False, str(e)); raise
        else:
            raise ValueError("limite directe non gérée : utiliser Bloquer, Débloquer ou « +N »")
        self._end(True)
        self._wake.set()
        return self.status()

    def set_allowed(self, allowed: bool, today_min: int | None = None) -> dict[str, Any]:
        """The equipment's state: allowed = UNLOCK_MIN per day (and, during a « +N », today's
        override = today_min: played + time left), blocked = limit 0 + FORCE_LOGOUT."""
        return self.set_limit(None if allowed else 0, today_min if allowed else None)

    # network side -------------------------------------------------------
    def _client(self):
        try:
            import psnfamily as pf
        except Exception as e:                 # library missing outside the image
            raise PS4Error(f"bibliothèque psnfamily absente : {e}") from e
        ts = self._tokens_get()
        if not ts:
            self.needs_reconnect = True
            raise PS4NeedReconnect("PSN non connecté (renseigner un npsso dans Réglages)")
        try:
            tokens = pf.TokenSet(**ts)
        except Exception as e:
            raise PS4NeedReconnect(f"jeton PSN illisible : {e}") from e
        return pf, tokens

    def _run(self, fn: Callable[[Any, Any], Any]) -> Any:
        """Runs fn(client, member) on a short-lived OhanaClient; persists refreshed tokens.
        fn receives the authenticated client and the target FamilyMember, returns a coroutine."""
        with self._op_lock:
            pf, tokens = self._client()

            async def runner():
                async with pf.OhanaClient(tokens=tokens) as c:
                    try:
                        member = await self._member(c)
                        return await fn(c, member)
                    finally:
                        try:
                            t = c.tokens
                            self._tokens_set({"access_token": t.access_token,
                                              "refresh_token": t.refresh_token,
                                              "access_expires_at": t.access_expires_at,
                                              "refresh_expires_at": t.refresh_expires_at})
                        except Exception:
                            pass
            try:
                res = asyncio.run(runner())
                self.needs_reconnect = False
                return res
            except PS4Error:
                raise
            except Exception as e:
                name = e.__class__.__name__
                if "Auth" in name or "scope" in str(e).lower() or "npsso" in str(e).lower():
                    self.needs_reconnect = True
                    raise PS4NeedReconnect("session PSN expirée : reconnecter (nouveau npsso)") from e
                raise PS4Error(str(e) or name) from e

    async def _member(self, c):
        kids = await c.get_children()
        for k in kids:
            if k.member_id == self._member_id:
                return k
        raise PS4Error(f"compte enfant {self._member_id} introuvable dans la famille")

    async def _apply_block(self, c, member):
        await c.set_on_limit_action(member.member_id, "FORCE_LOGOUT")
        await c.set_daily_limit(member.member_id, 0)
        await c.set_today_limit(member, 0)     # cut today's allowance right away

    async def _apply_unlock(self, c, member, today_min: int | None = None):
        await c.set_on_limit_action(member.member_id, "FORCE_LOGOUT")
        await c.set_daily_limit(member.member_id, self._unlock_min * 60)
        # « +N »: today's override covers the time played + the time left on the timer;
        # otherwise clear any override -> back to the daily allowance
        await c.set_today_limit(member, (today_min or 0) * 60)

    # enforce loop -------------------------------------------------------
    def _poll(self) -> None:
        """Reads today's limit and usage. Re-asserting « blocked » is the agent's job (runtime):
        it compares this reading with the equipment's state and writes again when they differ."""

        async def work(c, member):
            pt = await c.get_playtime(member.identity.account_id)
            snap = snapshot(pt, member)
            with self._lock:
                self._state = snap
                self.last_ok_ts = time.time()
                self.last_error = None
        try:
            self._run(lambda c, m: work(c, m))
        except PS4NeedReconnect as e:
            with self._lock:
                self.last_error = str(e)
        except PS4Error as e:
            msg = str(e)
            with self._lock:
                if msg != self.last_error:
                    self._event("error", f"lecture PSN en échec : {msg}")
                self.last_error = msg

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._poll()
            except Exception as e:                 # never let the thread die
                log.warning("ps4: enforce failed: %s", e)
            self._wake.wait(timeout=self._refresh_s)
            self._wake.clear()


class PS4Manager:
    """(Re)starts the service from the saved settings; same shape as NintendoManager so the
    page and the API treat the two consoles the same way. Connection = a PSN npsso +
    a chosen child account (both kept in the database, the token as a secret)."""

    def __init__(self, timezone: str = "Europe/Paris", unlock_min: int = DEFAULT_UNLOCK_MIN) -> None:
        self._tz = timezone
        self._unlock_min = unlock_min
        self._lock = threading.Lock()
        self.service: PS4Service | None = None
        # wired by Runtime (persisted in the database):
        self.tokens_get: Callable[[], dict | None] | None = None
        self.tokens_set: Callable[[dict | None], None] | None = None
        self.member_get: Callable[[], dict | None] | None = None   # {member_id, account_id, name, online_id}
        self.member_set: Callable[[dict | None], None] | None = None
        self.on_event: Callable[[str, str], None] | None = None

    def apply(self) -> None:
        """Start the service if a token and a chosen child are saved; stop it otherwise."""
        with self._lock:
            if self.service:
                self.service.stop()
                self.service = None
            tokens = self.tokens_get() if self.tokens_get else None
            member = self.member_get() if self.member_get else None
            if tokens and member and member.get("member_id"):
                self.service = PS4Service(
                    member["member_id"], member.get("account_id", ""),
                    member.get("name", ""), member.get("online_id", ""),
                    self._unlock_min, self._tz,
                    tokens_get=self.tokens_get, tokens_set=self.tokens_set, on_event=self.on_event)
                self.service.start()

    def shutdown(self) -> None:
        with self._lock:
            if self.service:
                self.service.stop()
                self.service = None

    @property
    def configured(self) -> bool:
        tokens = self.tokens_get() if self.tokens_get else None
        member = self.member_get() if self.member_get else None
        return bool(tokens and member and member.get("member_id"))

    def status(self) -> dict[str, Any]:
        svc = self.service
        if svc:
            return svc.status()
        tokens = self.tokens_get() if self.tokens_get else None
        return {"configured": False, "connected": bool(tokens)}

    # connection (no running service needed) -----------------------------
    def list_children(self, npsso: str | None = None) -> list[dict[str, str]]:
        """Authenticate (persisting the token) and return the family's child accounts."""
        try:
            import psnfamily as pf
        except Exception as e:
            raise PS4Error(f"bibliothèque psnfamily absente : {e}") from e

        async def runner():
            if npsso:
                async with pf.OhanaClient() as c:
                    await c.authenticate(npsso)
                    t = c.tokens
                    if self.tokens_set:
                        self.tokens_set({"access_token": t.access_token, "refresh_token": t.refresh_token,
                                         "access_expires_at": t.access_expires_at,
                                         "refresh_expires_at": t.refresh_expires_at})
                    kids = await c.get_children()
            else:
                ts = self.tokens_get() if self.tokens_get else None
                if not ts:
                    raise PS4NeedReconnect("PSN non connecté")
                async with pf.OhanaClient(tokens=pf.TokenSet(**ts)) as c:
                    kids = await c.get_children()
                    t = c.tokens
                    if self.tokens_set:
                        self.tokens_set({"access_token": t.access_token, "refresh_token": t.refresh_token,
                                         "access_expires_at": t.access_expires_at,
                                         "refresh_expires_at": t.refresh_expires_at})
            return [{"member_id": k.member_id, "account_id": k.identity.account_id,
                     "name": k.identity.display_name or k.identity.online_id or k.member_id,
                     "online_id": k.identity.online_id or ""} for k in kids]
        try:
            return asyncio.run(runner())
        except PS4Error:
            raise
        except Exception as e:
            name = e.__class__.__name__
            if "Auth" in name or "npsso" in str(e).lower():
                raise PS4NeedReconnect("npsso invalide ou expiré") from e
            raise PS4Error(str(e) or name) from e

    def _need(self) -> PS4Service:
        if self.service is None:
            raise PS4Error("PS4 non configurée (connecter PSN et choisir un compte)")
        return self.service

    def set_limit(self, minutes: int | None) -> dict[str, Any]:
        return self._need().set_limit(minutes)

    def set_allowed(self, allowed: bool, today_min: int | None = None) -> dict[str, Any]:
        return self._need().set_allowed(allowed, today_min)

    def peek(self) -> dict[str, Any]:
        """Status without asking Sony for a fresh reading (the agent's sync)."""
        svc = self.service
        return svc.status(wake=False) if svc else self.status()

    def refresh(self) -> None:
        svc = self.service
        if svc:
            svc.refresh()

    def cancel_wait(self) -> dict[str, Any]:
        return self._need().cancel_wait()

    @property
    def waiting(self) -> bool:
        svc = self.service
        return bool(svc and svc.waiting)
