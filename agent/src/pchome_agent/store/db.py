"""SQLite storage: latest host state, 10 s samples, band counters."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from ..bbox.models import Host
from ..profiles import Profile, Window

SCHEMA = """
CREATE TABLE IF NOT EXISTS hosts (
    mac        TEXT PRIMARY KEY,
    nickname   TEXT,
    last_json  TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS samples (
    ts     REAL NOT NULL,
    mac    TEXT NOT NULL,
    link   TEXT NOT NULL,
    active INTEGER NOT NULL,
    tx     INTEGER NOT NULL,
    rx     INTEGER NOT NULL,
    rssi   INTEGER
);
CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts);
CREATE INDEX IF NOT EXISTS samples_mac_ts ON samples(mac, ts);
CREATE TABLE IF NOT EXISTS counters (
    ts       REAL NOT NULL,
    scope    TEXT NOT NULL,      -- 'wifi24', 'wifi5', 'lan'
    rx_bytes INTEGER NOT NULL,
    tx_bytes INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS counters_scope_ts ON counters(scope, ts);
CREATE TABLE IF NOT EXISTS events (   -- journal of the agent's exchanges (box writes are in actions)
    ts      REAL NOT NULL,
    source  TEXT NOT NULL,             -- box, switch, ps4, agent
    level   TEXT NOT NULL,             -- info, ok, warn, error
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,   -- set from the page; overrides the environment (.env)
    value      TEXT NOT NULL,
    updated_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    always_free INTEGER NOT NULL,
    system      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS profile_windows (
    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    day        INTEGER NOT NULL,
    start_min  INTEGER NOT NULL,
    end_min    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    ts     REAL NOT NULL,
    mac    TEXT NOT NULL,
    enable INTEGER NOT NULL,   -- 1 = cut
    reason TEXT NOT NULL,
    result TEXT NOT NULL       -- ok, simulation, échec : ...
);
CREATE INDEX IF NOT EXISTS actions_ts ON actions(ts);
CREATE TABLE IF NOT EXISTS assignments (
    mac        TEXT PRIMARY KEY,
    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS presence (   -- rolling connection time per device, in hourly buckets
    hour    INTEGER NOT NULL,           -- epoch // 3600
    mac     TEXT NOT NULL,
    seconds REAL NOT NULL,              -- seconds the device was active during that hour
    PRIMARY KEY (hour, mac)
);
CREATE INDEX IF NOT EXISTS presence_hour ON presence(hour);
CREATE TABLE IF NOT EXISTS extra_grants (   -- « +N » play time granted on a console (to spot added time)
    ts      REAL NOT NULL,
    console TEXT NOT NULL,              -- 'switch' | 'ps4'
    minutes INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS extra_grants_ts ON extra_grants(ts);
"""

OPEN_NAME = "Pas de restriction"
CLOSED_NAME = "Pas d'internet"


class Store:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.executescript(SCHEMA)
            # two fixed profiles with fixed names (1: no restriction, 2: no Internet);
            # older databases are migrated (former "Parents" / "Tout ouvert" / "Tout fermé")
            for kind, name, free in ((1, OPEN_NAME, 1), (2, CLOSED_NAME, 0)):
                clash = self._db.execute("SELECT id FROM profiles WHERE name = ? AND system != ?",
                                         (name, kind)).fetchone()
                if clash:
                    self._db.execute("UPDATE profiles SET name = name || ' (ancien)' WHERE id = ?", (clash["id"],))
                if self._db.execute("SELECT 1 FROM profiles WHERE system = ?", (kind,)).fetchone():
                    self._db.execute("UPDATE profiles SET name = ? WHERE system = ?", (name, kind))
                else:
                    self._db.execute("INSERT INTO profiles(name, always_free, system) VALUES (?, ?, ?)",
                                     (name, free, kind))
            self._db.commit()

    # -- profiles ----------------------------------------------------------
    def _load_profile(self, row) -> Profile:
        ws = self._db.execute("SELECT day, start_min, end_min FROM profile_windows WHERE profile_id = ? "
                              "ORDER BY day, start_min", (row["id"],)).fetchall()
        return Profile(id=row["id"], name=row["name"], always_free=bool(row["always_free"]),
                       windows=tuple(Window(w["day"], w["start_min"], w["end_min"]) for w in ws),
                       system=int(row["system"]))

    def profiles(self) -> list[Profile]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM profiles ORDER BY system = 0, system, name").fetchall()
            return [self._load_profile(r) for r in rows]

    def profile(self, pid: int) -> Profile | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM profiles WHERE id = ?", (pid,)).fetchone()
            return self._load_profile(r) if r else None

    def parents_id(self) -> int:
        """Id of « Pas de restriction » (kept name for compatibility)."""
        with self._lock:
            return self._db.execute("SELECT id FROM profiles WHERE system = 1").fetchone()["id"]

    def closed_id(self) -> int:
        """Id of « Pas d\'internet », the profile of every device without an explicit choice."""
        with self._lock:
            return self._db.execute("SELECT id FROM profiles WHERE system = 2").fetchone()["id"]

    def save_profile(self, p: Profile) -> int:
        """Create (p.id == 0) or replace a profile. Raises ValueError on invalid or duplicate name."""
        p.validate()
        with self._lock, self._db:
            try:
                if p.id == 0:
                    pid = self._db.execute("INSERT INTO profiles(name, always_free) VALUES (?, ?)",
                                           (p.name.strip(), int(p.always_free))).lastrowid
                else:
                    cur = self._db.execute("SELECT system FROM profiles WHERE id = ?", (p.id,)).fetchone()
                    if not cur:
                        raise KeyError(p.id)
                    if cur["system"]:
                        raise ValueError("les plannings « Pas de restriction » et « Pas d\'internet » ne se modifient pas")
                    self._db.execute("UPDATE profiles SET name = ?, always_free = ? WHERE id = ?",
                                     (p.name.strip(), int(p.always_free), p.id))
                    pid = p.id
            except sqlite3.IntegrityError as e:
                raise ValueError(f"un planning « {p.name.strip()} » existe déjà") from e
            self._db.execute("DELETE FROM profile_windows WHERE profile_id = ?", (pid,))
            self._db.executemany("INSERT INTO profile_windows(profile_id, day, start_min, end_min) VALUES (?,?,?,?)",
                                 [(pid, w.day, w.start, w.end) for w in p.windows])
            return pid

    def delete_profile(self, pid: int) -> None:
        with self._lock, self._db:
            r = self._db.execute("SELECT system FROM profiles WHERE id = ?", (pid,)).fetchone()
            if not r:
                raise KeyError(pid)
            if r["system"]:
                raise ValueError("les plannings « Pas de restriction » et « Pas d\'internet » ne se suppriment pas")
            # devices of this profile fall back to « Pas d\'internet » (assignment rows cascade)
            self._db.execute("DELETE FROM profiles WHERE id = ?", (pid,))

    def assignments(self) -> dict[str, int]:
        with self._lock:
            return {r["mac"]: r["profile_id"] for r in self._db.execute("SELECT mac, profile_id FROM assignments")}

    def assign(self, mac: str, pid: int | None) -> None:
        mac = mac.lower()
        with self._lock, self._db:
            if not self._db.execute("SELECT 1 FROM hosts WHERE mac = ?", (mac,)).fetchone():
                raise KeyError(mac)
            if pid is None:
                self._db.execute("DELETE FROM assignments WHERE mac = ?", (mac,))
                return
            if not self._db.execute("SELECT 1 FROM profiles WHERE id = ?", (pid,)).fetchone():
                raise KeyError(pid)
            self._db.execute("INSERT INTO assignments(mac, profile_id) VALUES (?, ?) "
                             "ON CONFLICT(mac) DO UPDATE SET profile_id = excluded.profile_id", (mac, pid))

    def record_hosts(self, ts: float, hosts: Iterable[Host]) -> None:
        with self._lock, self._db:
            for h in hosts:
                if not h.mac:
                    continue
                self._db.execute(
                    "INSERT INTO hosts(mac, last_json, first_seen, last_seen) VALUES (?,?,?,?) "
                    "ON CONFLICT(mac) DO UPDATE SET last_json=excluded.last_json, last_seen=excluded.last_seen",
                    (h.mac, json.dumps(h.to_dict()), ts, ts))
                if h.active:
                    self._db.execute(
                        "INSERT INTO samples(ts, mac, link, active, tx, rx, rssi) VALUES (?,?,?,?,?,?,?)",
                        (ts, h.mac, h.link, 1, h.tx_usage, h.rx_usage, h.rssi))

    # -- connection time (presence) -------------------------------------------
    def add_presence(self, hour: int, deltas: dict[str, float]) -> None:
        """Add `seconds` of connection time to each mac in the given hourly bucket."""
        if not deltas:
            return
        with self._lock, self._db:
            self._db.executemany(
                "INSERT INTO presence(hour, mac, seconds) VALUES (?,?,?) "
                "ON CONFLICT(hour, mac) DO UPDATE SET seconds = seconds + excluded.seconds",
                [(hour, mac, float(s)) for mac, s in deltas.items() if s > 0])

    def presence_since(self, since_hour: int) -> dict[str, float]:
        """Total connection seconds per mac over the buckets at or after `since_hour`."""
        with self._lock:
            rows = self._db.execute(
                "SELECT mac, SUM(seconds) AS s FROM presence WHERE hour >= ? GROUP BY mac", (since_hour,)).fetchall()
        return {r["mac"]: r["s"] for r in rows}

    # -- extra play time granted on a console (« +N ») ------------------------
    def record_grant(self, console: str, minutes: int, ts: float | None = None) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO extra_grants(ts, console, minutes) VALUES (?,?,?)",
                             (time.time() if ts is None else ts, console, int(minutes)))

    def grants_since(self, since_ts: float) -> list[dict[str, Any]]:
        """Each « +N » granted since `since_ts`, newest first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, console, minutes FROM extra_grants WHERE ts >= ? ORDER BY ts DESC",
                (since_ts,)).fetchall()
        return [dict(r) for r in rows]

    def settings(self) -> dict[str, str]:
        with self._lock:
            return {r["key"]: r["value"] for r in self._db.execute("SELECT key, value FROM settings")}

    def set_settings(self, values: dict[str, str | None]) -> None:
        """None removes the key (back to the environment value)."""
        with self._lock, self._db:
            for k, v in values.items():
                if v is None:
                    self._db.execute("DELETE FROM settings WHERE key = ?", (k,))
                else:
                    self._db.execute("INSERT INTO settings(key, value, updated_ts) VALUES (?,?,?) "
                                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                                     "updated_ts = excluded.updated_ts", (k, v, time.time()))

    def set_nickname(self, mac: str, nickname: str | None) -> bool:
        """Name chosen by the user, kept by the agent only (never written to the box).
        Empty or None clears it. Returns False if the device is unknown."""
        value = (nickname or "").strip() or None
        with self._lock, self._db:
            cur = self._db.execute("UPDATE hosts SET nickname = ? WHERE mac = ?", (value, mac.lower()))
            return cur.rowcount == 1

    def record_counter(self, ts: float, scope: str, rx_bytes: int, tx_bytes: int) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO counters(ts, scope, rx_bytes, tx_bytes) VALUES (?,?,?,?)",
                             (ts, scope, rx_bytes, tx_bytes))

    def purge(self, before_ts: float) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM samples WHERE ts < ?", (before_ts,))
            self._db.execute("DELETE FROM counters WHERE ts < ?", (before_ts,))
            self._db.execute("DELETE FROM actions WHERE ts < ?", (before_ts - 6 * 86400,))  # ~7 days
            self._db.execute("DELETE FROM events WHERE ts < ?", (before_ts - 6 * 86400,))   # ~7 days
            # connection time and « +N » grants kept ~8 days (the longest window is 1 week)
            self._db.execute("DELETE FROM presence WHERE hour < ?", (int((before_ts - 7 * 86400) // 3600),))
            self._db.execute("DELETE FROM extra_grants WHERE ts < ?", (before_ts - 7 * 86400,))

    # -- journal of exchanges (Nintendo, box reads, settings) ------------------
    def record_event(self, source: str, level: str, message: str, ts: float | None = None) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO events(ts, source, level, message) VALUES (?,?,?,?)",
                             (time.time() if ts is None else ts, source, level, message))

    def events(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT ts, source, level, message FROM events ORDER BY ts DESC LIMIT ?",
                                    (limit,)).fetchall()
        return [dict(r) for r in rows]

    # -- enforcement journal -------------------------------------------------
    def record_action(self, ts: float, mac: str, enable: bool, reason: str, result: str) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO actions(ts, mac, enable, reason, result) VALUES (?,?,?,?,?)",
                             (ts, mac, int(enable), reason, result))

    def actions(self, limit: int = 50, changes_only: bool = True) -> list[dict[str, Any]]:
        q = "SELECT a.ts, a.mac, a.enable, a.reason, a.result, h.nickname, h.last_json FROM actions a " \
            "LEFT JOIN hosts h ON h.mac = a.mac "
        if changes_only:
            q += "WHERE a.reason NOT LIKE '%(réécriture)' "
        q += "ORDER BY a.ts DESC LIMIT ?"
        with self._lock:
            rows = self._db.execute(q, (limit,)).fetchall()
        out = []
        for r in rows:
            host = json.loads(r["last_json"])["hostname"] if r["last_json"] else ""
            out.append({"ts": r["ts"], "mac": r["mac"], "name": r["nickname"] or host or r["mac"],
                        "cut": bool(r["enable"]), "reason": r["reason"], "result": r["result"]})
        return out

    def set_box_control(self, mac: str, enable: bool) -> None:
        """Reflect a successful write in the cached box state until the next poll."""
        with self._lock, self._db:
            r = self._db.execute("SELECT last_json FROM hosts WHERE mac = ?", (mac,)).fetchone()
            if r:
                d = json.loads(r["last_json"])
                d["parental_enable"] = bool(enable)
                self._db.execute("UPDATE hosts SET last_json = ? WHERE mac = ?", (json.dumps(d), mac))

    def hosts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT mac, nickname, last_json, first_seen, last_seen FROM hosts").fetchall()
        out = []
        for r in rows:
            d = json.loads(r["last_json"])
            d.update(nickname=r["nickname"], first_seen=r["first_seen"], last_seen=r["last_seen"])
            out.append(d)
        return out

    def samples_since(self, since_ts: float) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(
                "SELECT ts, mac, tx, rx FROM samples WHERE ts >= ? ORDER BY mac, ts", (since_ts,)).fetchall()

    def counters_since(self, scope: str, since_ts: float) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(
                "SELECT ts, rx_bytes, tx_bytes FROM counters WHERE scope = ? AND ts >= ? ORDER BY ts",
                (scope, since_ts)).fetchall()
