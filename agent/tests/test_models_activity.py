import json
from pathlib import Path

from pchome_agent.activity import activity, integrate
from pchome_agent.api import build_activity, build_devices
from pchome_agent.bbox.models import Host, fix_text
from pchome_agent.store.db import Store

FIX = json.loads((Path(__file__).parent / "fixtures" / "hosts.json").read_text())
RAW = FIX[0]["hosts"]["list"]


def hosts():
    return [Host.from_api(h) for h in RAW]


def test_fix_text_repairs_mojibake_and_keeps_clean_text():
    assert fix_text("GÃ©nÃ©rique") == "Générique"
    assert fix_text("Générique") == "Générique"
    assert fix_text(None) == ""


def test_links_from_real_box_answer():
    hs = hosts()
    assert len(hs) == 28
    assert sum(h.active for h in hs) == 13
    links = {h.link for h in hs}
    assert {"Ethernet", "Wifi 2.4", "Wifi 5"} <= links
    for h in hs:
        if h.link == "Ethernet":
            assert not h.is_wifi and h.band is None and h.tx_usage == 0
        else:
            assert h.is_wifi and h.band is not None


def test_integrate_holds_rate_until_next_sample_and_caps_gaps():
    s = [(0.0, 10, 1), (10.0, 0, 0), (20.0, 5, 5)]
    assert integrate(s, end_ts=30.0, max_gap_s=30) == (10 * 10 + 5 * 10, 1 * 10 + 5 * 10)
    # a 1000 s gap (agent stopped) counts for max_gap_s only
    assert integrate([(0.0, 1, 0)], end_ts=1000.0, max_gap_s=30) == (30.0, 0.0)


def test_activity_groups_by_mac():
    rows = [{"ts": 0.0, "mac": "a", "tx": 1, "rx": 2}, {"ts": 10.0, "mac": "a", "tx": 0, "rx": 0},
            {"ts": 0.0, "mac": "b", "tx": 0, "rx": 0}]
    out = activity(rows, end_ts=20.0, max_gap_s=30)
    assert out["a"]["total"] == 30.0
    assert out["b"]["total"] == 0.0


def test_store_and_views_end_to_end():
    st = Store(":memory:")
    hs = hosts()
    st.record_hosts(1000.0, hs)
    st.record_hosts(1010.0, hs)
    wifi = build_devices(st, "wifi")
    eth = build_devices(st, "ethernet")
    assert wifi and all(d["is_wifi"] for d in wifi)
    assert eth and not any(d["is_wifi"] for d in eth)
    assert len(wifi) + len(eth) == 28
    act = build_activity(st, "5", poll_hosts_s=10, now=1020.0)
    assert act["devices"], "active Wi-Fi devices must appear"
    assert all(d["link"].startswith("Wifi") for d in act["devices"])
    totals = [d["total"] for d in act["devices"]]
    assert totals == sorted(totals, reverse=True)
    now = build_activity(st, "now", poll_hosts_s=10, now=1020.0)
    assert len(now["devices"]) == sum(1 for h in hs if h.active and h.is_wifi)


def test_unknown_window_is_rejected():
    st = Store(":memory:")
    try:
        build_activity(st, "7", poll_hosts_s=10)
    except ValueError:
        return
    raise AssertionError("window 7 must be refused")


def test_units_kbps_to_mbps_and_bytes():
    st = Store(":memory:")
    h = next(x for x in hosts() if x.is_wifi and x.active)
    from dataclasses import replace
    busy = replace(h, tx_usage=8000, rx_usage=0)      # 8000 kbit/s = 8 Mbit/s = 1 MB/s
    st.record_hosts(0.0, [busy])
    st.record_hosts(10.0, [busy])
    now = build_activity(st, "now", poll_hosts_s=10, now=20.0)
    assert now["unit"] == "Mbit/s" and now["devices"][0]["total"] == 8.0
    win = build_activity(st, "5", poll_hosts_s=10, now=20.0)
    assert win["unit"].startswith("bytes")
    assert win["devices"][0]["total"] == 8000 * 125 * 20      # 20 s at 1 MB/s


def test_ethernet_port_and_speed():
    eth = [x for x in hosts() if not x.is_wifi and x.active]
    assert eth and all(x.eth_port and x.eth_speed == 1000 for x in eth)
    assert all(x.eth_port is None for x in hosts() if x.is_wifi)


def test_password_and_token_from_environment(tmp_path):
    from pchome_agent.config import Config
    f = tmp_path / "pw"
    f.write_text("from-file\n")
    assert Config.from_env({"BBOX_PASSWORD_FILE": str(f)}).bbox_password() == "from-file"
    c = Config.from_env({"BBOX_PASSWORD_FILE": str(f), "BBOX_PASSWORD": "from-env", "APP_TOKEN": " t0k "})
    assert c.bbox_password() == "from-env" and c.app_token() == "t0k"
    assert Config.from_env({"APP_TOKEN_FILE": ""}).app_token() is None


def test_absurd_box_rates_are_dropped():
    from pchome_agent.activity import activity, plausible
    assert plausible(4194303, 0) == (0, 0) and plausible(3050402, 3050402) == (0, 0)
    assert plausible(120000, 800) == (120000, 800)
    rows = [{"ts": 0, "mac": "m", "tx": 1000, "rx": 0}, {"ts": 10, "mac": "m", "tx": 4194303, "rx": 0}]
    assert activity(rows, 20, 30)["m"]["tx"] == 1000 * 10
