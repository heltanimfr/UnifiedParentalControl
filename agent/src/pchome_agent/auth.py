"""Login for the page: one user and one password (AUTH_USER / AUTH_PASSWORD).

Without AUTH_PASSWORD (password None), the password is today's date (DDMMYYYY, local time):
mode chosen by the user on 2026-11-15 and kept on the NAS, knowing it is easy to guess.

Failed attempts are limited per address and journaled. A successful login gives a signed
session cookie valid until midnight. The secret that signs sessions is kept in the database,
so a restart does not log people out.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

COOKIE = "pchome_session"
MAX_FAILURES = 5
LOCK_S = 900                 # after MAX_FAILURES failures within LOCK_S: refused for LOCK_S


class TooManyAttempts(Exception):
    pass


class PasswordAuth:
    def __init__(self, user: str, password: str | None, timezone: str, store, clock=time.time) -> None:
        self.user = user
        self.daily = password is None             # password = date of the day
        self._password = b"" if password is None else password.encode()
        self.tz = ZoneInfo(timezone)
        self.store = store
        self._clock = clock
        self._fail: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        saved = store.settings().get("session_secret")
        if not saved:
            saved = secrets.token_hex(32)
            store.set_settings({"session_secret": saved})
        # the password is mixed in: changing it invalidates the sessions already issued
        self._secret = hashlib.sha256(saved.encode() + b"\0" + self._password).digest()

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), self.tz)

    def _next_midnight(self) -> float:
        now = self._now()
        return (now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()

    def password_of_the_day(self) -> str:
        return self._now().strftime("%d%m%Y")

    def _sign(self, payload: str) -> str:
        return hmac.new(self._secret, payload.encode(), hashlib.sha256).hexdigest()

    # -- login -----------------------------------------------------------------
    def login(self, user: str, password: str, addr: str) -> tuple[str, int]:
        """Returns (cookie value, max-age in seconds). Raises TooManyAttempts or ValueError."""
        now = self._clock()
        with self._lock:
            recent = [t for t in self._fail.get(addr, []) if now - t < LOCK_S]
            self._fail[addr] = recent
            if len(recent) >= MAX_FAILURES:
                raise TooManyAttempts(f"trop d'essais : réessayer dans {int((LOCK_S - (now - recent[0])) // 60) + 1} min")
        # bytes: compare_digest raises TypeError on non-ASCII str; both sides always evaluated
        ok_user = hmac.compare_digest(str(user).strip().lower().encode(), self.user.lower().encode())
        expected = self.password_of_the_day().encode() if self.daily else self._password
        given = str(password).strip() if self.daily else str(password)
        ok_pass = hmac.compare_digest(given.encode(), expected)
        ok = ok_user and ok_pass
        if not ok:
            with self._lock:
                self._fail.setdefault(addr, []).append(now)
            self.store.record_event("agent", "warn", f"connexion refusée depuis {addr}")
            raise ValueError("identifiant ou mot de passe incorrect")
        with self._lock:
            self._fail.pop(addr, None)
        exp = int(self._next_midnight())
        payload = f"{self.user}.{exp}"
        self.store.record_event("agent", "info", f"connexion de {self.user} depuis {addr}")
        return f"{payload}.{self._sign(payload)}", max(60, exp - int(now))

    def valid(self, cookie_value: str | None) -> bool:
        if not cookie_value:
            return False
        try:
            user, exp, sig = cookie_value.rsplit(".", 2)
            exp_ts = int(exp)
        except ValueError:
            return False
        if not hmac.compare_digest(sig.encode(), self._sign(f"{user}.{exp}").encode()):
            return False
        return user == self.user and exp_ts > self._clock()
