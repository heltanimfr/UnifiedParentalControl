"""Connection time (presence) + console « +N » grants, and the /api/usage view."""
from __future__ import annotations

from pchome_agent.api import Ctx, build_usage
from pchome_agent.collector import Collector
from pchome_agent.store.db import Store
from test_models_activity import RAW, hosts

HOUR = 3600


class HostsClient:
    """Minimal box client: returns the fixture hosts, with a controllable clock."""

    def __init__(self):
        self.now = 1_000_000.0

    def hosts(self):
        return RAW


def test_collector_accrues_connection_time_capped():
    import pchome_agent.collector as mod
    c = HostsClient()
    store = Store(":memory:")
    col = Collector(c, store, 10, 60, 24)
    saved = mod.time.time
    try:
        mod.time.time = lambda: c.now
        col.poll_hosts()                 # first poll: one interval (10 s)
        c.now += 10
        col.poll_hosts()                 # +10 s real
        c.now += 10_000                  # long gap -> capped at 3 * 10 s
        col.poll_hosts()
    finally:
        mod.time.time = saved
    n_active = sum(h.active for h in hosts())
    per_mac = store.presence_since(0)
    assert len(per_mac) == n_active       # only active devices accrue
    assert max(per_mac.values()) == 10 + 10 + 30   # 10 (first) + 10 (real) + 30 (cap)


def test_presence_accumulates_and_sums_over_window():
    s = Store(":memory:")
    base = 1_000_000  # epoch, hour = base // 3600
    h = base // HOUR
    s.add_presence(h, {"aa": 10.0, "bb": 5.0})
    s.add_presence(h, {"aa": 20.0})          # same bucket -> adds
    s.add_presence(h + 1, {"aa": 7.0})       # next bucket
    totals = s.presence_since(h)
    assert totals == {"aa": 37.0, "bb": 5.0}
    # a later cutoff drops the first bucket
    assert s.presence_since(h + 1) == {"aa": 7.0}
    # empty / non-positive deltas are ignored
    s.add_presence(h, {})
    s.add_presence(h, {"cc": 0.0, "dd": -3.0})
    assert "cc" not in s.presence_since(h) and "dd" not in s.presence_since(h)


def test_presence_purge_keeps_eight_days():
    s = Store(":memory:")
    now = 10_000_000.0
    old = int((now - 9 * 86400) // HOUR)     # beyond the ~8-day retention
    recent = int((now - 2 * 86400) // HOUR)
    s.add_presence(old, {"aa": 1.0})
    s.add_presence(recent, {"aa": 2.0})
    s.purge(now - 24 * HOUR)                  # before_ts as the collector passes it
    assert s.presence_since(0) == {"aa": 2.0}


def test_grants_record_sum_and_purge():
    s = Store(":memory:")
    now = 5_000_000.0
    s.record_grant("switch", 30, ts=now - 3600)
    s.record_grant("switch", 15, ts=now - 1800)
    s.record_grant("ps4", 60, ts=now - 600)
    s.record_grant("switch", 99, ts=now - 9 * 86400)   # too old, purged
    s.purge(now - 24 * HOUR)
    g = s.grants_since(now - 2 * HOUR)
    assert [x["minutes"] for x in g] == [60, 15, 30]   # newest first
    assert sum(x["minutes"] for x in g if x["console"] == "switch") == 45


def test_build_usage_excludes_no_restriction_and_sums_grants():
    s = Store(":memory:")
    now = 2_000_000.0
    s.record_hosts(now, hosts())
    macs = [h.mac for h in hosts() if h.active]
    restricted, free = macs[0], macs[1]
    # « free » is explicitly put on « Pas de restriction » -> must not appear
    s.assign(free, s.parents_id())
    hbucket = int(now // HOUR)
    s.add_presence(hbucket, {restricted: 1200.0, free: 900.0})
    s.record_grant("ps4", 60, ts=now - 1800)
    s.record_grant("switch", 30, ts=now - 1800)
    out = build_usage(s, "24h", now=now, ctx=Ctx())
    shown = {d["mac"]: d for d in out["devices"]}
    assert restricted in shown and free not in shown
    assert shown[restricted]["connected_s"] == 1200
    assert out["added"]["ps4"] == {"minutes": 60, "count": 1}
    assert out["added"]["switch"] == {"minutes": 30, "count": 1}
    assert out["window"] == "24h"


def test_build_usage_traffic_only_wifi_and_capped_flag():
    s = Store(":memory:")
    now = 2_000_000.0
    s.record_hosts(now, hosts())
    eth = next(h.mac for h in hosts() if h.active and h.link == "Ethernet")
    wifi = next(h.mac for h in hosts() if h.active and h.link.startswith("Wifi"))
    hbucket = int(now // HOUR)
    s.add_presence(hbucket, {eth: 60.0, wifi: 60.0})
    # 24 h window: within the 24 h sample retention -> not capped
    out = build_usage(s, "24h", retention_s=24 * HOUR, now=now, ctx=Ctx())
    shown = {d["mac"]: d for d in out["devices"]}
    assert out["traffic_capped"] is False
    assert shown[eth]["traffic_bytes"] is None          # Ethernet: no per-device volume
    assert "traffic_bytes" in shown[wifi]               # Wi-Fi: field present (may be 0)
    # 1-week window exceeds retention -> capped
    assert build_usage(s, "168h", retention_s=24 * HOUR, now=now)["traffic_capped"] is True


def test_build_usage_rejects_unknown_window():
    s = Store(":memory:")
    try:
        build_usage(s, "3h", now=1.0)
    except ValueError:
        return
    raise AssertionError("an unknown window must raise ValueError")
