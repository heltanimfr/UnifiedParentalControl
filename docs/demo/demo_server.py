"""Demo instance of the page, for screenshots and trying the UI without a box.

Serves the real page and API on http://127.0.0.1:8099/ with an in-memory database seeded
from the anonymised test fixture (no box, no Nintendo or Sony account, nothing is written
anywhere). Consoles are simulated.

    cd agent && PYTHONPATH=src:tests python ../docs/demo/demo_server.py
"""
from __future__ import annotations

import time

from pchome_agent.api import Ctx, make_handler, serve
from pchome_agent.config import Config
from pchome_agent.profiles import Profile, Window
from pchome_agent.runtime import Runtime
from pchome_agent.store.db import Store
from test_models_activity import hosts

NAMES = {   # fixture hostname -> demo nickname
    "device-00": "PS4", "device-01": "Shield TV (Ethernet)", "device-15": "Shield TV (Wi-Fi)",
    "device-02": "Switch (dock)", "device-12": "Switch", "device-05": "Laptop Alice",
    "device-08": "Laptop Bob", "device-09": "Parents' PC", "device-07": "Printer",
    "device-13": "Phone Alice", "device-14": "Phone Bob", "device-18": "Phone Parent",
    "device-24": "NAS", "device-20": "Camera garden", "device-06": "Living room TV",
}


class Box:
    def reconfigure(self, password, connect_ip):
        pass


class Enforcer:
    mode, protected = "on", frozenset()

    def poke(self):
        pass

    def status(self):
        return {"mode": self.mode, "scheduler_ok": True, "last_run": time.time() - 20, "last_error": None}


class Switch:
    configured, waiting = True, False

    def __init__(self):
        self.mode = {"mode": "blocked"}

    def apply(self, token, device_id):
        pass

    def status(self):
        now = time.time()
        return {"configured": True, "mode": self.mode["mode"], "last_ok_ts": now, "last_error": None,
                "command": None, "choices": [0, None], "extra_choices": [15, 30, 60, 120, 180],
                "console": {"name": "Switch", "limit_min": 0, "played_min": 52, "remaining_min": 0,
                            "ends_at": None, "blocked": True}}

    def set_limit(self, minutes):
        self.mode = {"mode": "blocked" if minutes == 0 else "unlocked"}
        return self.status()

    def add_time(self, minutes):
        self.mode = {"mode": "extra"}
        return self.status()

    def end_extra(self):
        return self.set_limit(0)


class PS4:
    configured, waiting = True, False

    def apply(self):
        pass

    def status(self):
        return {"configured": True, "connected": True, "needs_reconnect": False, "mode": "unlocked",
                "extra_active": False, "unlock_min": 240, "last_ok_ts": time.time(), "last_error": None,
                "command": None, "choices": [0, None], "extra_choices": [30, 60, 120],
                "playable_until": time.time() + 95 * 60,
                "child": {"name": "Bob", "online_id": "bob_demo", "limit_min": 240, "used_min": 145,
                          "remaining_min": 95, "on_limit": "FORCE_LOGOUT"}}


def seed() -> tuple[Store, Runtime]:
    store = Store(":memory:")
    hs = hosts()
    now = time.time()
    store.record_hosts(now - 60, hs)
    store.record_hosts(now, hs)
    by_name = {h.hostname: h.mac for h in hs}
    for host, nick in NAMES.items():
        store.set_nickname(by_name[host], nick)
    week = range(5)
    school = store.save_profile(Profile(0, "School days", False,
                                        tuple(Window(d, s, e) for d in week for s, e in ((7 * 60, 8 * 60), (17 * 60, 20 * 60)))
                                        + tuple(Window(d, 9 * 60, 21 * 60) for d in (5, 6))))
    tv = store.save_profile(Profile(0, "TV", False, tuple(Window(d, 18 * 60, 20 * 60 + 30) for d in range(7))))
    adults = store.parents_id()
    for host, pid in {"device-13": school, "device-14": school, "device-05": school, "device-08": school,
                      "device-01": tv, "device-15": tv, "device-09": adults, "device-18": adults,
                      "device-07": adults}.items():
        store.assign(by_name[host], pid)
    env = {"BBOX_PASSWORD": "demo", "BBOX_IP": "192.168.1.254", "ENFORCE": "on",
           "PROTECTED_MACS": f"{by_name['device-24']},{by_name['device-09']}",
           "NINTENDO_MAC": by_name["device-12"], "PS4_MAC": by_name["device-00"]}
    ctx = Ctx()
    r = Runtime(Config.from_env(env), store, Box(), ctx, Enforcer(), Switch(), PS4())
    r.apply_all()
    r.update_nintendo([by_name["device-12"], by_name["device-02"]], None)
    r.update_ps4([by_name["device-00"]])
    r.update_tv([by_name["device-01"], by_name["device-15"]], tv)
    r.update_phones([by_name["device-13"], by_name["device-14"]])
    r.phone_add(by_name["device-13"], 60)
    hour = int(now // 3600)
    for h in range(hour - 30, hour + 1):
        store.add_presence(h, {by_name["device-13"]: 1500, by_name["device-14"]: 900,
                               by_name["device-01"]: 600 if h % 24 in (18, 19, 20) else 0,
                               by_name["device-05"]: 1200 if h % 24 in (17, 18, 19) else 0})
    store.record_grant("switch", 30, now - 7200)
    store.record_grant("tv", 60, now - 3 * 3600)
    store.record_grant("phone", 60, now - 600)
    for dt, src, lvl, msg in ((5400, "switch", "info", "mode de la console : bloquée (Internet coupé)"),
                              (3600, "ps4", "ok", "« Débloquer » appliqué sur PSN"),
                              (1200, "tv", "ok", "TV : +60 min, Internet ouvert jusqu'à 21:30"),
                              (600, "phone", "ok", "téléphone Phone Alice : +60 min"),
                              (60, "agent", "info", "réglages : 2 téléphone(s) d'enfant")):
        store.record_event(src, lvl, msg, now - dt)
    return store, r


class Collector:
    last_ok_ts = time.time()
    last_error = None
    mac_filter = None

    class client:
        last_latency_s = 0.05


if __name__ == "__main__":
    store, runtime = seed()
    httpd = serve("127.0.0.1", 8099, make_handler(store, Collector(), None, 10, runtime.ctx,
                                                   runtime.enforcer, runtime))
    print("demo on http://127.0.0.1:8099/")
    httpd.serve_forever()
