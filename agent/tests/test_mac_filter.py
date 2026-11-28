"""Wi-Fi MAC filtering of the box, shown per device (read only)."""
from __future__ import annotations

import json
import threading
import urllib.request

from pchome_agent.api import Ctx, make_handler, serve
from pchome_agent.collector import Collector
from pchome_agent.store.db import Store
from test_models_activity import hosts


class FakeClient:
    def __init__(self, acl):
        self.acl = acl

    def wireless_acl(self):
        if isinstance(self.acl, Exception):
            raise self.acl
        return self.acl


def collector(acl):
    return Collector(FakeClient(acl), Store(":memory:"), 10, 60, 24)


def test_allowed_macs_read_lowercase_and_disabled_rules_ignored():
    c = collector({"enable": 1, "rules": [{"id": 1, "enable": 1, "macaddress": "02:00:00:00:00:0A"},
                                          {"id": 2, "enable": 0, "macaddress": "02:00:00:00:00:04"}]})
    c.poll_mac_filter()
    assert c.mac_filter == {"enable": True, "macs": {"02:00:00:00:00:0a"}}


def test_read_failure_keeps_last_value():
    c = collector(OSError("box down"))
    c.mac_filter = {"enable": True, "macs": {"x"}}
    c.poll_mac_filter()
    assert c.mac_filter == {"enable": True, "macs": {"x"}}


def _devices(acl):
    store = Store(":memory:")
    store.record_hosts(1.0, hosts())
    col = collector(acl)
    col.poll_mac_filter()
    h = serve("127.0.0.1", 0, make_handler(store, col, None, 10, Ctx()))
    threading.Thread(target=h.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{h.server_port}/api/devices") as r:
            return {d["mac"]: d for d in json.load(r)["devices"]}
    finally:
        h.shutdown()


def test_badge_per_device():
    devs = _devices({"enable": 1, "rules": [{"id": 1, "enable": 1, "macaddress": "02:00:00:00:00:03"}]})
    assert devs["02:00:00:00:00:03"]["mac_filter"] == "allowed"      # Wi-Fi, listed
    assert devs["02:00:00:00:00:05"]["mac_filter"] == "denied"       # Wi-Fi, not listed
    assert devs["02:00:00:00:00:00"]["mac_filter"] is None           # Ethernet: not concerned


def test_no_badge_when_filtering_is_off():
    devs = _devices({"enable": 0, "rules": [{"id": 1, "enable": 1, "macaddress": "02:00:00:00:00:03"}]})
    assert all(d["mac_filter"] is None for d in devs.values())
