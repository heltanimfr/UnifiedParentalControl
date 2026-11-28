"""Per-device activity over a time window, from 10 s samples of instantaneous usage.

The box gives an instantaneous rate per Wi-Fi device (txUsage / rxUsage) and no
per-device byte counter. Volume over a window is therefore an estimate: each
sample's rate is held until the next sample (left Riemann sum). A gap longer than
`max_gap_s` (agent stopped, box unreachable) counts for `max_gap_s` only.
Unit: calibrated on 2026-11-13 against the exact byte counter of the 2.4 GHz band
(295 MB over 420 s): 1 unit ~ 120 bytes/s, i.e. the rate is in kbit/s (125 bytes/s).
txUsage is traffic from the box to the device (download), rxUsage the other way.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Iterable, Sequence

WINDOWS_MIN = (5, 15, 30, 60)
KBPS_TO_BYTES_PER_S = 125.0
# The box sends absurd rates when a device switches Wi-Fi band (seen on 2026-11-14:
# 4194303 = 2^22-1, and 3050402 in both directions, i.e. 3 Gb/s). Above this, the sample is dropped.
MAX_PLAUSIBLE_KBPS = 2_400_000


def plausible(tx: int, rx: int) -> tuple[int, int]:
    """(tx, rx), or (0, 0) for a sample the box got wrong."""
    if tx >= MAX_PLAUSIBLE_KBPS or rx >= MAX_PLAUSIBLE_KBPS:
        return 0, 0
    return tx, rx


def integrate(samples: Sequence[tuple[float, int, int]], end_ts: float,
              max_gap_s: float) -> tuple[float, float]:
    """samples: (ts, tx, rx) sorted by ts. Returns (tx_volume, rx_volume)."""
    tx = rx = 0.0
    for i, (ts, s_tx, s_rx) in enumerate(samples):
        nxt = samples[i + 1][0] if i + 1 < len(samples) else end_ts
        dt = min(max(nxt - ts, 0.0), max_gap_s)
        tx += s_tx * dt
        rx += s_rx * dt
    return tx, rx


def activity(rows: Iterable, end_ts: float, max_gap_s: float) -> dict[str, dict[str, float]]:
    """rows: objects with ts, mac, tx, rx, sorted by mac then ts."""
    per_mac: dict[str, list[tuple[float, int, int]]] = defaultdict(list)
    for r in rows:
        per_mac[r["mac"]].append((r["ts"], *plausible(r["tx"], r["rx"])))
    out = {}
    for mac, s in per_mac.items():
        tx, rx = integrate(s, end_ts, max_gap_s)
        out[mac] = {"tx": tx, "rx": rx, "total": tx + rx, "samples": len(s)}
    return out
