"""Polls the box at a fixed pace and fills the store. Read-only."""
from __future__ import annotations

import logging
import threading
import time

from .bbox.client import BboxClient, BboxError
from .bbox.models import Host
from .store.db import Store

log = logging.getLogger(__name__)


class Collector:
    def __init__(self, client: BboxClient, store: Store, poll_hosts_s: float,
                 poll_stats_s: float, raw_retention_h: float) -> None:
        self.client = client
        self.store = store
        self.poll_hosts_s = poll_hosts_s
        self.poll_stats_s = poll_stats_s
        self.raw_retention_s = raw_retention_h * 3600
        self._stop = threading.Event()
        self.last_ok_ts: float | None = None
        self.started_ts = time.time()
        self.last_error: str | None = None
        self._last_hosts_ts: float | None = None   # for the per-device connection-time accrual
        # Wi-Fi MAC filtering of the box: None until read; then {"enable": bool, "macs": set of allowed MACs}
        self.mac_filter: dict | None = None

    def poll_hosts(self) -> None:
        ts = time.time()
        hosts = [Host.from_api(h) for h in self.client.hosts()]
        self.store.record_hosts(ts, hosts)
        # Accrue connection time for the active devices: real elapsed since the last poll,
        # capped at 3 polls so a stop or an unreachable box doesn't count as presence.
        delta = self.poll_hosts_s if self._last_hosts_ts is None else min(ts - self._last_hosts_ts,
                                                                          3 * self.poll_hosts_s)
        if delta > 0:
            self.store.add_presence(int(ts // 3600), {h.mac: delta for h in hosts if h.active and h.mac})
        self._last_hosts_ts = ts
        self.last_ok_ts = ts

    def poll_stats(self) -> None:
        ts = time.time()
        for band, scope in (("24", "wifi24"), ("5", "wifi5")):
            s = self.client.band_stats(band)
            self.store.record_counter(ts, scope, int(s["rx"]["bytes"]), int(s["tx"]["bytes"]))
        lan = self.client.lan_stats()
        self.store.record_counter(ts, "lan", int(lan["rx"]["bytes"]), int(lan["tx"]["bytes"]))
        # Per-port counters, kept for analysis: their refresh pace and the index-to-port mapping
        # are not understood yet (values unchanged over 10 s on 2026-11-13).
        for p in lan.get("port") or []:
            self.store.record_counter(ts, f"lan_port{p['index']}", int(p["rx"]["bytes"]), int(p["tx"]["bytes"]))
        self.store.purge(ts - self.raw_retention_s)
        self.poll_mac_filter()

    def poll_mac_filter(self) -> None:
        try:
            acl = self.client.wireless_acl()
        except (BboxError, OSError, KeyError, ValueError, IndexError, TypeError) as e:
            log.warning("MAC filtering not read: %s", e)
            return
        self.mac_filter = {"enable": bool(int(acl.get("enable") or 0)),
                           "macs": {r["macaddress"].lower() for r in acl.get("rules") or []
                                    if r.get("macaddress") and int(r.get("enable") or 0)}}

    def _event(self, level: str, message: str) -> None:
        try:
            self.store.record_event("box", level, message)
        except Exception as e:       # a failing journal (SQLite) must not kill the loop
            log.warning("journal write failed: %s", e)

    def run(self) -> None:
        next_hosts = next_stats = time.monotonic()
        while not self._stop.is_set():
            now = time.monotonic()
            try:
                if now >= next_hosts:
                    next_hosts = now + self.poll_hosts_s
                    self.poll_hosts()
                if now >= next_stats:
                    next_stats = now + self.poll_stats_s
                    self.poll_stats()
                if self.last_error:
                    self._event("ok", "lecture de la box rétablie")
                self.last_error = None
            except Exception as e:      # box answers vary (IndexError, TypeError, IncompleteRead, sqlite...): never die
                msg = str(e) or e.__class__.__name__
                if msg != self.last_error:          # once per new error, not every round
                    self._event("error", f"lecture de la box en échec : {msg}")
                self.last_error = msg
                log.warning("poll failed: %s", e, exc_info=not isinstance(e, (BboxError, OSError)))
            self._stop.wait(max(0.2, min(next_hosts, next_stats) - time.monotonic()))

    def stop(self) -> None:
        self._stop.set()
