"""Nintendo Switch parental controls, through Nintendo's parental controls app API.

Unofficial API, used through the pynintendoparental library (reverse-engineered endpoints).
The library is asyncio-based: it runs in its own event loop thread, and the HTTP handler
calls it through run_coroutine_threadsafe.

Settings sent to Nintendo reach the console only when the console is online.

Modes (chosen in the page, saved by the agent): blocked (daily limit 0), unlocked (no limit),
extra (« +N »: daily limit = already played + N, i.e. N minutes from now). When the added time
is used up, or at midnight, the agent sets the console back to blocked. « +N » uses the daily
limit and not Nintendo's extra playing time: on 2026-11-14 extra time accepted by Nintendo was
not fetched by the console (and blocked other changes with 409), while limit changes were.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

# Daily limits (minutes): 0 = blocked, None = no limit. « +N » offered: N minutes of play from now.
LIMIT_CHOICES = (0, 30, 60, 120, 180)
EXTRA_CHOICES = (15, 30, 60, 120, 180)
MAX_LIMIT_MIN = 360          # library bound (validate_max_daily_playtime)
MODES = ("blocked", "unlocked", "extra")
CALL_TIMEOUT_S = 60          # extra playing time changes poll Nintendo for a few seconds
PENDING_REFRESH_S = 10       # Nintendo re-read pace while a command waits for the console
CONSOLE_WAIT_S = 600         # a command not fetched by the console after this is reported "no answer"
# A command accepted by Nintendo often reaches the console only when sent a second time (seen on
# 2026-11-14). Relaunch: the play timer settings already saved at Nintendo are sent again,
# unchanged (same request as Block / Unblock), at these delays after acceptance. Never the extra
# time itself, which would add up.
NUDGE_AFTER_S = (20, 90)
# Command life: sending -> accepted (by Nintendo) -> received (by the console) | refused | no_answer | abandoned
WAITING = ("sending", "accepted")


class NintendoError(Exception):
    pass


class NintendoBusy(NintendoError):
    """A previous command still waits for the console."""


def snapshot(dev: Any, now: float | None = None) -> dict[str, Any]:
    """Plain dict of the fields the page needs, from a pynintendoparental Device."""
    now = time.time() if now is None else now
    limit = dev.limit_time
    if limit is not None and limit < 0:
        limit = None
    extra = dev.extra_playing_time
    unlimited = limit is None or extra == -1
    remaining = None if unlimited else max(0, int(dev.today_time_remaining or 0))
    return {
        "device_id": dev.device_id,
        "name": dev.name,
        "model": getattr(dev, "model", None),
        "limit_min": None if limit is None else int(limit),
        "blocked": limit == 0 and not extra and bool(dev.forced_termination_mode),
        "extra_min": extra or None,          # extra time granted today, -1 = unlimited
        "played_min": int(dev.today_playing_time or 0),
        "remaining_min": remaining,
        # estimate: Nintendo counts play time only, a pause pushes it back
        "ends_at": now + remaining * 60 if remaining else None,
        "suspend_at_limit": bool(dev.forced_termination_mode),
        "last_sync": dev.last_sync,
    }


class NintendoService:
    """Keeps a fresh view of one console and applies the page's choices."""

    def __init__(self, session_token: str, device_id: str | None = None, timezone: str = "Europe/Paris",
                 refresh_s: float = 60.0, loop: asyncio.AbstractEventLoop | None = None,
                 mode_get: Callable[[], dict | None] | None = None,
                 mode_set: Callable[[dict], None] | None = None,
                 on_event: Callable[[str, str], None] | None = None) -> None:
        self._event = on_event or (lambda level, msg: None)      # journal of the page (level, message)
        self._mode_mem: dict | None = None
        self._mode_get = mode_get or (lambda: self._mode_mem)
        self._mode_set = mode_set or (lambda m: setattr(self, "_mode_mem", m))
        self._token = session_token
        self._want_id = device_id
        self._tz = timezone
        self._refresh_s = refresh_s
        self._own_loop = loop is None
        self._loop = loop or asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="nintendo", daemon=True)
        self._lock = threading.Lock()
        self._session = None
        self._parental = None
        self._task = None
        self.last_error: str | None = None
        self.last_ok_ts: float | None = None
        self._state: dict[str, Any] | None = None
        self.command: dict[str, Any] | None = None
        self._wakeup: asyncio.Event | None = None

    # lifecycle -----------------------------------------------------------
    def start(self) -> None:
        if self._own_loop:
            self._thread.start()
        self._task = asyncio.run_coroutine_threadsafe(self._refresh_loop(), self._loop)

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self._session:
            try:
                asyncio.run_coroutine_threadsafe(self._session.close(), self._loop).result(timeout=5)
            except Exception as e:
                log.debug("nintendo: session close: %s", e)
        if self._own_loop:
            self._loop.call_soon_threadsafe(self._loop.stop)

    # page side -----------------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"configured": True, "console": dict(self._state) if self._state else None,
                    "last_ok_ts": self.last_ok_ts, "last_error": self.last_error,
                    "command": dict(self.command) if self.command else None,
                    "mode": (self._mode_get() or {}).get("mode"),
                    "choices": list(LIMIT_CHOICES), "extra_choices": list(EXTRA_CHOICES)}

    def _today(self) -> str:
        return datetime.now(ZoneInfo(self._tz)).date().isoformat()

    def _save_mode(self, mode: str) -> None:
        self._mode_set({"mode": mode, "day": self._today(), "ts": time.time()})
        log.info("nintendo: console mode %s", mode)
        self._event("info", "mode de la console : " + {"blocked": "bloquée (Internet coupé)",
                                                        "unlocked": "débloquée (Internet suit le planning)",
                                                        "extra": "temps ajouté (Internet ouvert jusqu'à la fin)"}[mode])

    @property
    def waiting(self) -> bool:
        with self._lock:
            return bool(self.command and self.command["status"] in WAITING)

    def cancel_wait(self) -> dict[str, Any]:
        with self._lock:
            c = self.command
            if c and c["status"] in WAITING:
                c.update(status="abandoned", done_ts=time.time())
                self._event("info", f"« {c['label']} » : attente de la console annulée")
        return self.status()

    def _begin(self, label: str, kind: str) -> None:
        with self._lock:
            c = self.command
            if c and c["status"] in WAITING:
                raise NintendoBusy(f"« {c['label']} » attend encore la console : attendre, ou « Annuler l'attente »")
            self._event("info", f"« {label} » : envoi à Nintendo")
            self.command = {"label": label, "kind": kind, "status": "sending", "sent_ts": time.time(),
                            "accepted_ts": None, "done_ts": None, "error": None, "extra_before": None,
                            "nudges": 0, "nudge_ts": None}

    def _end(self, ok: bool, error: str | None = None) -> None:
        with self._lock:
            if not self.command:
                return
            label = self.command["label"]
            if ok:
                self.command.update(status="accepted", accepted_ts=time.time())
                self._event("ok", f"« {label} » accepté par Nintendo, en attente de la console")
            else:
                self.command.update(status="refused", error=error, done_ts=time.time())
                self._event("error", f"« {label} » refusé : {error}")

    def set_limit(self, minutes: int | None) -> dict[str, Any]:
        """minutes: 0 = blocked, 1..360 = daily limit, None = no limit."""
        if minutes is not None and not (isinstance(minutes, int) and 0 <= minutes <= MAX_LIMIT_MIN):
            raise ValueError(f"minutes must be null or an integer between 0 and {MAX_LIMIT_MIN}")
        label = "Bloquer" if minutes == 0 else "Débloquer" if minutes is None else f"Limite {minutes} min"
        mode = "blocked" if minutes == 0 else "unlocked" if minutes is None else None
        self._begin(label, "limit")
        return self._call(self._apply_limit(minutes), mode)

    def end_extra(self) -> dict[str, Any]:
        """« Arrêter le temps ajouté » : what the end of the « +N » does, now (back to blocked)."""
        if (self._mode_get() or {}).get("mode") != "extra":
            raise ValueError("aucun temps ajouté en cours sur la Switch")
        self._event("info", "temps ajouté arrêté depuis la page : retour à « bloquée »")
        return self.set_limit(0)

    def add_time(self, minutes: int) -> dict[str, Any]:
        """Gives `minutes` of play from now (daily limit = played + minutes); back to blocked when used up."""
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= MAX_LIMIT_MIN:
            raise ValueError(f"minutes must be an integer between 1 and {MAX_LIMIT_MIN}")
        self._begin(f"+{minutes} min", "limit")
        return self._call(self._add_time(minutes), "extra")

    # asyncio side --------------------------------------------------------
    def _call(self, coro, mode: str | None = None) -> dict[str, Any]:
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            fut.result(timeout=CALL_TIMEOUT_S)
        except NintendoError as e:
            self._end(False, str(e))
            raise
        except Exception as e:                      # library and HTTP errors, reported to the page
            log.warning("nintendo: change refused: %s", e)
            if "409" in str(e):
                msg = "Nintendo attend encore que la console récupère une demande précédente : réessayer dans une minute"
            else:
                msg = str(e) or e.__class__.__name__
            self._end(False, msg)
            raise NintendoError(msg) from e
        self._end(True)
        if mode:
            self._save_mode(mode)
        self._kick()
        return self.status()

    def _kick(self) -> None:
        """Re-read Nintendo now (then every PENDING_REFRESH_S while a command waits)."""
        if self._wakeup is not None:
            self._loop.call_soon_threadsafe(self._wakeup.set)

    def _track(self, dev: Any, snap: dict[str, Any]) -> None:
        """Marks the waiting command as received once the console has fetched it."""
        with self._lock:
            c = self.command
            if not c or c["status"] != "accepted":
                return
            now = time.time()
            # every command is a play timer change: the console has it once it has synchronised
            if dev.last_sync and dev.last_sync >= c["sent_ts"] - 1:
                c.update(status="received", done_ts=dev.last_sync)
                log.info("nintendo: « %s » received by the console", c["label"])
                self._event("ok", f"« {c['label']} » reçu par la console ({round(dev.last_sync - c['sent_ts'])} s après l'envoi)")
            elif now - c["sent_ts"] > CONSOLE_WAIT_S:
                c.update(status="no_answer", done_ts=now)
                log.warning("nintendo: « %s » not fetched by the console after %ss", c["label"], CONSOLE_WAIT_S)
                self._event("warn", f"« {c['label']} » : pas de réponse de la console en {CONSOLE_WAIT_S // 60} min "
                                    "(éteinte, en veille prolongée ou hors ligne ?)")

    async def _connect(self) -> None:
        import aiohttp
        from pynintendoparental import Authenticator, NintendoParental

        if self._session is None:
            self._session = aiohttp.ClientSession()
        auth = Authenticator(session_token=self._token, client_session=self._session)
        await auth.async_complete_login(use_session_token=True)
        self._parental = await NintendoParental.create(auth, timezone=self._tz, lang="fr-FR")

    def _device(self):
        devs = self._parental.devices if self._parental else {}
        if self._want_id:
            dev = devs.get(self._want_id)
            if dev is None:
                raise NintendoError(f"console {self._want_id} not found on the Nintendo account")
            return dev
        if len(devs) != 1:
            raise NintendoError(f"{len(devs)} consoles on the Nintendo account: set NINTENDO_DEVICE_ID")
        return next(iter(devs.values()))

    async def _refresh(self) -> None:
        if self._parental is None:
            await self._connect()
        else:
            await self._parental.update()
        dev = self._device()
        snap = snapshot(dev)
        if self.last_error:
            self._event("ok", "lecture Nintendo rétablie")
        with self._lock:
            self._state = snap
            self.last_ok_ts = time.time()
            self.last_error = None
        self._track(dev, snap)
        await self._maybe_nudge(dev)
        await self._maybe_close(snap)

    async def _maybe_close(self, snap: dict[str, Any]) -> None:
        """« +N » used up, or a new day: back to blocked (« après, tout est fermé »)."""
        m = self._mode_get() or {}
        if m.get("mode") != "extra" or self.waiting:
            return
        new_day = m.get("day") != self._today()
        if not new_day and snap.get("remaining_min") != 0:
            return
        label = "Fin du temps ajouté" + (" (minuit)" if new_day else "")
        try:
            self._begin(label, "limit")
        except NintendoBusy:
            return
        try:
            await self._apply_limit(0)
        except Exception as e:                      # retried at the next round
            log.warning("nintendo: « %s » refused: %s", label, e)
            self._end(False, str(e) or e.__class__.__name__)
            return
        self._end(True)
        self._save_mode("blocked")

    async def _maybe_nudge(self, dev: Any) -> None:
        """Sends the saved play timer settings again, unchanged, while the console has not fetched a command."""
        with self._lock:
            c = self.command
            if not c or c["status"] != "accepted":
                return
            n = c["nudges"]
            if n >= len(NUDGE_AFTER_S) or time.time() - c["accepted_ts"] < NUDGE_AFTER_S[n]:
                return
            c.update(nudges=n + 1, nudge_ts=time.time())
        try:
            await dev._api.async_update_play_timer(dev.device_id, dev.parental_control_settings["playTimerRegulations"])
            log.info("nintendo: « %s » not fetched yet, settings sent again (%d)", c["label"], n + 1)
            self._event("info", f"« {c['label']} » pas encore reçu : relance {n + 1} envoyée")
        except Exception as e:                      # e.g. 409 while Nintendo still waits: the next round retries
            log.warning("nintendo: relaunch of « %s » refused: %s", c["label"], e)
            self._event("warn", f"« {c['label']} » : relance {n + 1} refusée par Nintendo ({e})")

    async def _refresh_loop(self) -> None:
        self._wakeup = asyncio.Event()
        while True:
            try:
                await self._refresh()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("nintendo: refresh failed: %s", e)
                msg = str(e) or e.__class__.__name__
                if msg != self.last_error:          # once per new error, not every round
                    self._event("error", f"lecture Nintendo en échec : {msg}")
                with self._lock:
                    self.last_error = msg
                self._parental = None              # reconnect on the next round
            pace = PENDING_REFRESH_S if self.waiting else self._refresh_s
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=pace)
            except asyncio.TimeoutError:
                pass
            self._wakeup.clear()

    async def _add_time(self, minutes: int) -> None:
        if self._parental is None:
            await self._connect()
        await self._parental.update()                 # fresh played time before computing
        dev = self._device()
        played = int(dev.today_playing_time or 0)
        limit = played + minutes
        if limit > MAX_LIMIT_MIN:
            raise NintendoError(f"déjà {played} min jouées aujourd'hui : Nintendo n'accepte pas plus de "
                                f"{MAX_LIMIT_MIN // 60} h par jour, choisir moins")
        await self._apply_limit(limit)
        log.info("nintendo: +%s min of play from now (daily limit %s min, %s already played)", minutes, limit, played)

    async def _apply_limit(self, minutes: int | None) -> None:
        from pynintendoparental.enum import RestrictionMode

        if self._parental is None:
            await self._connect()
        dev = self._device()
        # The library refuses limit changes while extra time is granted for the day.
        if dev.extra_playing_time:
            await dev.cancel_extra_time()
        if minutes is None:
            await dev.update_max_daily_playtime(-1)
        else:
            # Suspend the game at the limit (an alarm alone does not stop it).
            if not dev.forced_termination_mode:
                await dev.set_restriction_mode(RestrictionMode.FORCED_TERMINATION)
            await dev.update_max_daily_playtime(minutes)
        log.info("nintendo: daily limit set to %s", "none" if minutes is None else f"{minutes} min")
        await self._refresh()


class NintendoManager:
    """Owns the asyncio loop; (re)starts the service when the settings change and runs the
    one-time login from the page (link to open, npf... link to paste back)."""

    def __init__(self, timezone: str = "Europe/Paris") -> None:
        self._tz = timezone
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, name="nintendo", daemon=True).start()
        self._lock = threading.Lock()
        self.service: NintendoService | None = None
        self._pending = None          # (aiohttp session, Authenticator) between start and finish
        self.mode_get: Callable[[], dict | None] | None = None   # set by Runtime (saved in the database)
        self.mode_set: Callable[[dict], None] | None = None
        self.on_event: Callable[[str, str], None] | None = None  # set by Runtime (journal)

    def _run(self, coro, timeout: float = CALL_TIMEOUT_S):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=timeout)

    def apply(self, session_token: str | None, device_id: str | None) -> None:
        with self._lock:
            if self.service:
                self.service.stop()
                self.service = None
            if session_token:
                self.service = NintendoService(session_token, device_id, self._tz, loop=self._loop,
                                               mode_get=self.mode_get, mode_set=self.mode_set,
                                               on_event=self.on_event)
                self.service.start()

    @property
    def configured(self) -> bool:
        return self.service is not None

    def status(self) -> dict[str, Any]:
        svc = self.service
        return svc.status() if svc else {"configured": False}

    def set_limit(self, minutes: int | None) -> dict[str, Any]:
        svc = self.service
        if svc is None:
            raise NintendoError("console Nintendo non configurée")
        return svc.set_limit(minutes)

    def add_time(self, minutes: int) -> dict[str, Any]:
        svc = self.service
        if svc is None:
            raise NintendoError("console Nintendo non configurée")
        return svc.add_time(minutes)

    def cancel_wait(self) -> dict[str, Any]:
        svc = self.service
        if svc is None:
            raise NintendoError("console Nintendo non configurée")
        return svc.cancel_wait()

    def end_extra(self) -> dict[str, Any]:
        svc = self.service
        if svc is None:
            raise NintendoError("console Nintendo non configurée")
        return svc.end_extra()

    @property
    def waiting(self) -> bool:
        svc = self.service
        return bool(svc and svc.waiting)

    # one-time login ------------------------------------------------------
    def login_start(self) -> str:
        async def start():
            import aiohttp
            from pynintendoparental import Authenticator
            await self._drop_pending()
            session = aiohttp.ClientSession()
            auth = Authenticator(client_session=session)
            self._pending = (session, auth)
            return auth.login_url
        return self._run(start())

    def login_finish(self, url: str) -> tuple[str, list[dict[str, str]]]:
        """Returns (session_token, [{"id", "name"}...])."""
        if not url.strip().startswith("npf"):
            raise ValueError("le lien doit commencer par npf (lien du bouton « Sélectionner ce compte »)")

        async def finish():
            from pynintendoparental import NintendoParental
            if self._pending is None:
                raise NintendoError("connexion non commencée : cliquer d'abord sur « Se connecter »")
            _, auth = self._pending
            try:
                await auth.async_complete_login(url.strip())
                parental = await NintendoParental.create(auth, timezone=self._tz, lang="fr-FR")
                consoles = [{"id": d.device_id, "name": d.name} for d in parental.devices.values()]
                return auth.session_token, consoles
            finally:
                await self._drop_pending()
        try:
            return self._run(finish())
        except (ValueError, NintendoError):
            raise
        except Exception as e:
            raise NintendoError(f"connexion refusée par Nintendo : {e or e.__class__.__name__}") from e

    async def _drop_pending(self) -> None:
        if self._pending:
            session, _ = self._pending
            self._pending = None
            await session.close()
