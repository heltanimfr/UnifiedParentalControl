"""Settings from the page: saved in the database, override the environment, applied live."""
from __future__ import annotations

import json

import pytest

from pchome_agent import runtime as rt
from pchome_agent.api import Ctx
from pchome_agent.bbox.client import BboxClient, BboxError, _PinnedHTTPSHandler
from pchome_agent.config import Config
from pchome_agent.runtime import Runtime, parse_macs
from pchome_agent.store.db import Store

ENV = {"BBOX_PASSWORD": "env-pw", "BBOX_IP": "192.168.1.254", "ENFORCE": "dry",
       "PROTECTED_MACS": "AA:AA:AA:AA:AA:01", "NINTENDO_MAC": "02:00:00:00:00:a1"}


class FakeClient:
    def __init__(self):
        self.calls = []

    def reconfigure(self, password, connect_ip):
        self.calls.append((password(), connect_ip))


class FakeEnforcer:
    mode, protected = "off", frozenset()


class FakeNintendo:
    configured = False
    waiting = False

    def __init__(self):
        self.applied = []
        self.writes = []

    def apply(self, token, device_id):
        self.applied.append((token, device_id))
        self.configured = bool(token)

    def status(self):
        return {"configured": self.configured, "console": None}

    def login_finish(self, url):
        return "secret-token", [{"id": "dev1", "name": "Switch salon"}]

    def set_allowed(self, allowed):
        self.writes.append(allowed)
        return self.status()


@pytest.fixture
def env():
    store = Store(":memory:")
    r = Runtime(Config.from_env(ENV), store, FakeClient(), Ctx(), FakeEnforcer(), FakeNintendo())
    r.apply_all()
    return r


def test_environment_is_the_starting_value(env):
    assert env.client.calls[-1] == ("env-pw", "192.168.1.254")
    assert env.enforcer.mode == "dry"
    assert env.ctx.protected == env.enforcer.protected == {"aa:aa:aa:aa:aa:01"}
    pub = env.public()
    assert pub["box"] == {"ip": "192.168.1.254", "ip_source": "env", "password_set": True, "password_source": "env"}
    assert pub["nintendo"]["macs"] == ["02:00:00:00:00:a1"] and not pub["nintendo"]["connected"]


def test_secrets_never_in_public_view(env):
    env.store.set_settings({"bbox_password": "page-pw", "nintendo_session_token": "tok"})
    text = json.dumps(env.public())
    assert "page-pw" not in text and "tok" not in text and "env-pw" not in text


def test_box_checked_before_saving(env, monkeypatch):
    seen = []

    class Probe:
        def __init__(self, url, pw, connect_ip=None):
            seen.append((pw(), connect_ip))
            self.ok = pw() == "good"

        def check_login(self):
            if not self.ok:
                raise BboxError("login refused (HTTP 401)")

    monkeypatch.setattr(rt, "BboxClient", Probe)
    with pytest.raises(BboxError):
        env.update_box("192.168.1.1", "bad")
    assert "bbox_password" not in env.store.settings()          # nothing saved
    env.update_box("192.168.1.1", "good")
    assert env.store.settings()["bbox_password"] == "good"
    assert env.client.calls[-1] == ("good", "192.168.1.1")
    assert env.public()["box"]["password_source"] == "page"
    env.update_box("", None)                                    # empty password = keep, empty IP = by name
    assert seen[-1] == ("good", None) and env.client.calls[-1] == ("good", None)
    with pytest.raises(ValueError):
        env.update_box("300.1.1.1", None)


def test_enforce_and_protected_applied_live(env):
    env.update_enforce("on")
    assert env.enforcer.mode == "on" and env.public()["enforce"]["source"] == "page"
    with pytest.raises(ValueError):
        env.update_enforce("maybe")
    env.update_protected(["AA:AA:AA:AA:AA:02", "aa:aa:aa:aa:aa:03"])
    assert env.ctx.protected == env.enforcer.protected == {"aa:aa:aa:aa:aa:02", "aa:aa:aa:aa:aa:03"}
    env.update_protected([])                                    # empty list is a real choice, not "back to .env"
    assert env.ctx.protected == frozenset()
    with pytest.raises(ValueError):
        env.update_protected(["not-a-mac"])


def test_nintendo_login_and_logout(env):
    consoles = env.nintendo_login_finish("npf54789befb391a838://auth#session_token_code=x")
    assert consoles == [{"id": "dev1", "name": "Switch salon"}]
    assert env.nintendo.applied[-1] == ("secret-token", "dev1")   # single console chosen automatically
    pub = env.public()["nintendo"]
    assert pub["connected"] and pub["device_id"] == "dev1" and pub["consoles"] == consoles
    env.update_nintendo("dev1")
    assert env.nintendo_macs == {"02:00:00:00:00:a1"}           # NINTENDO_MAC: migrated into the Switch equipment
    env.nintendo_logout()
    assert env.nintendo.applied[-1] == (None, None) and not env.public()["nintendo"]["connected"]


def test_parse_macs():
    assert parse_macs("AA:BB:CC:DD:EE:FF, ,aa:bb:cc:dd:ee:ff") == ["aa:bb:cc:dd:ee:ff"]
    with pytest.raises(ValueError):
        parse_macs([1])


def test_client_pins_the_box_address():
    c = BboxClient("https://mabbox.bytel.fr/api/v1", lambda: "x")
    assert not any(isinstance(h, _PinnedHTTPSHandler) for h in c._opener.handlers)
    c.reconfigure(lambda: "y", "192.168.1.254")
    pinned = [h for h in c._opener.handlers if isinstance(h, _PinnedHTTPSHandler)]
    assert pinned and pinned[0].ip == "192.168.1.254" and c._password() == "y"


class StatusNintendo(FakeNintendo):
    def __init__(self, console, age_s=10):
        super().__init__()
        self.configured = True
        self._c, self._age = console, age_s

    def apply(self, token, device_id):          # stays connected: the token is not what is tested here
        self.applied.append((token, device_id))

    def status(self):
        import time
        return {"configured": True, "console": self._c, "last_ok_ts": time.time() - self._age}


def test_settings_changes_are_journaled(env):
    env.update_enforce("on")
    env.update_protected(["aa:aa:aa:aa:aa:02"])
    msgs = [e["message"] for e in env.store.events()]
    assert any("application des plannings active" in m for m in msgs)
    assert any("1 appareil(s) protégé(s)" in m for m in msgs)
    assert any("migration 0.21" in m for m in msgs)               # the start-up migration is journaled
    assert all(e["source"] == "agent" for e in env.store.events())
