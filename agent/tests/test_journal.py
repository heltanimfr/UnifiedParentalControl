"""Journal of the agent's exchanges: box writes + Nintendo, box reads, settings."""
from __future__ import annotations

from pchome_agent.api import build_journal
from pchome_agent.collector import Collector
from pchome_agent.store.db import Store
from test_models_activity import hosts


def test_journal_merges_and_hides_routine_rewrites():
    s = Store(":memory:")
    s.record_hosts(1.0, hosts())
    s.record_action(10.0, "02:00:00:00:00:03", True, "planning Pas d'internet : coupé (écart corrigé)", "ok")
    s.record_action(20.0, "02:00:00:00:00:03", True, "planning Pas d'internet : coupé (réécriture)", "ok")
    s.record_action(25.0, "02:00:00:00:00:04", False, "planning X : libre (écart corrigé)", "échec : HTTP 500")
    s.record_event("switch", "ok", "« Bloquer » reçu par la console", ts=30.0)
    j = build_journal(s)
    assert [i["ts"] for i in j] == [30.0, 25.0, 10.0]                     # newest first, no routine rewrite
    assert j[0]["source"] == "switch" and j[1]["level"] == "error" and "échec" in j[1]["message"]
    assert "Internet coupé" in j[2]["message"] and j[2]["source"] == "box"
    assert len(build_journal(s, routine=True)) == 4


class FailingClient:
    def __init__(self):
        self.fail = True

    def hosts(self):
        if self.fail:
            raise OSError("box injoignable")
        return []

    def band_stats(self, band):
        return {"rx": {"bytes": "0"}, "tx": {"bytes": "0"}}

    def lan_stats(self):
        return {"rx": {"bytes": "0"}, "tx": {"bytes": "0"}, "port": []}

    def wireless_acl(self):
        return {"enable": 0, "rules": []}


def test_box_read_errors_logged_once_then_recovery():
    s = Store(":memory:")
    cl = FailingClient()
    c = Collector(cl, s, 0.01, 0.01, 24)
    import threading, time
    t = threading.Thread(target=c.run, daemon=True)
    t.start()
    time.sleep(0.5)                                                       # several failed rounds (0.2 s min each)
    cl.fail = False
    time.sleep(0.5)
    c.stop()
    t.join(1)
    msgs = [e["message"] for e in reversed(s.events())]
    assert msgs.count("lecture de la box en échec : box injoignable") == 1
    assert msgs[-1] == "lecture de la box rétablie"


def test_collector_survives_unexpected_exception():
    import threading, time

    class Weird(FailingClient):
        def hosts(self):
            if self.fail:
                raise IndexError("list index out of range")
            return []

    s = Store(":memory:")
    cl = Weird()
    c = Collector(cl, s, 0.01, 0.01, 24)
    t = threading.Thread(target=c.run, daemon=True)
    t.start()
    time.sleep(0.5)
    assert t.is_alive() and c.last_error == "list index out of range"
    cl.fail = False
    time.sleep(0.5)
    c.stop()
    t.join(1)
    assert c.last_error is None and c.last_ok_ts is not None


def test_collector_survives_a_failing_journal():
    import threading, time

    class BadStore(Store):
        def record_event(self, *a, **k):
            raise RuntimeError("database is locked")

    cl = FailingClient()
    c = Collector(cl, BadStore(":memory:"), 0.01, 0.01, 24)
    t = threading.Thread(target=c.run, daemon=True)
    t.start()
    time.sleep(0.5)
    alive = t.is_alive()
    cl.fail = False
    time.sleep(0.5)
    c.stop()
    t.join(1)
    assert alive and c.last_error is None and c.last_ok_ts is not None
