"""Nicknames: kept by the agent across restarts, exposed in views, settable through the API."""
import json
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from pchome_agent.api import build_activity, build_devices, make_handler, serve
from pchome_agent.store.db import Store
from test_models_activity import hosts


def _seeded(path):
    st = Store(str(path))
    st.record_hosts(1000.0, hosts())
    st.record_hosts(1010.0, hosts())
    return st


def _wifi_active_mac(st):
    return next(d["mac"] for d in build_devices(st, "wifi") if d["active"])


def test_nickname_survives_restart_and_box_refresh(tmp_path):
    db = tmp_path / "a.sqlite"
    st = _seeded(db)
    mac = _wifi_active_mac(st)
    assert st.set_nickname(mac.upper(), "  Prise salon ")
    st.record_hosts(1020.0, hosts())          # a new box poll must not erase it
    st2 = Store(str(db))                        # agent restart
    d = next(x for x in build_devices(st2, None) if x["mac"] == mac)
    assert d["nickname"] == "Prise salon"
    act = build_activity(st2, "now", poll_hosts_s=10, now=1020.0)
    row = next(x for x in act["devices"] if x["mac"] == mac)
    assert row["name"] == "Prise salon" and row["hostname"].startswith("device-")
    assert "parental_enable" in row and "parental_status" in row


def test_empty_nickname_clears_and_unknown_device_is_refused(tmp_path):
    st = _seeded(tmp_path / "b.sqlite")
    mac = _wifi_active_mac(st)
    st.set_nickname(mac, "X")
    assert st.set_nickname(mac, "   ")
    assert next(x for x in build_devices(st, None) if x["mac"] == mac)["nickname"] is None
    assert not st.set_nickname("02:ff:ff:ff:ff:ff", "Inconnu")


@pytest.fixture
def api(tmp_path):
    st = _seeded(tmp_path / "c.sqlite")
    col = SimpleNamespace(last_ok_ts=None, last_error=None, client=SimpleNamespace(last_latency_s=None))
    httpd = serve("127.0.0.1", 0, make_handler(st, col, "tok", 10))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield st, f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def _put(url, body, token="tok"):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="PUT",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_api_put_nickname(api):
    st, base = api
    mac = _wifi_active_mac(st)
    assert _put(f"{base}/api/devices/{mac}/nickname", {"nickname": "Tél. Alex"}) == (200, {"mac": mac, "nickname": "Tél. Alex"})
    assert next(x for x in build_devices(st, None) if x["mac"] == mac)["nickname"] == "Tél. Alex"
    assert _put(f"{base}/api/devices/{mac}/nickname", {"nickname": "x"}, token="bad")[0] == 401
    assert _put(f"{base}/api/devices/not-a-mac/nickname", {"nickname": "x"})[0] == 400
    assert _put(f"{base}/api/devices/{mac}/nickname", {"nickname": "x" * 41})[0] == 400
    assert _put(f"{base}/api/devices/{mac}/nickname", {"nickname": 3})[0] == 400
    assert _put(f"{base}/api/devices/02:ff:ff:ff:ff:ff/nickname", {"nickname": "x"})[0] == 404
