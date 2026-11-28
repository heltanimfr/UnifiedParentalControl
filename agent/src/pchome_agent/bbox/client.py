"""Client for the Bbox local API.

Reads: hosts, stats, parental-control scheduler. The only write is
set_host_control() (PUT /parentalcontrol/hosts), used by the enforcer behind its
guards. POST is used for login and logout only.
"""
from __future__ import annotations

import http.client
import http.cookiejar
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

log = logging.getLogger(__name__)


class BboxError(RuntimeError):
    pass


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connects to a fixed IP address but checks the certificate against the URL host name
    (the box answers on its IP with a certificate for mabbox.bytel.fr)."""
    pin_ip: str | None = None

    def connect(self) -> None:
        sock = socket.create_connection((self.pin_ip or self.host, self.port or 443), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, ip: str) -> None:
        super().__init__()
        self.ip = ip

    def https_open(self, req):
        def conn(host, **kw):
            c = _PinnedHTTPSConnection(host, **kw)
            c.pin_ip = self.ip
            return c
        return self.do_open(conn, req, context=self._context)


class BboxClient:
    def __init__(self, base_url: str, password: Callable[[], str], timeout: float = 8.0,
                 opener: urllib.request.OpenerDirector | None = None, connect_ip: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._password = password
        self.timeout = timeout
        self.connect_ip = connect_ip
        self._jar = http.cookiejar.CookieJar()
        self._fixed_opener = opener is not None
        self._opener = opener or self._build_opener()
        self._lock = threading.Lock()
        self._logged_in = False
        self.last_latency_s: float | None = None

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: list = [urllib.request.HTTPCookieProcessor(self._jar)]
        if self.connect_ip:
            handlers.append(_PinnedHTTPSHandler(self.connect_ip))
        return urllib.request.build_opener(*handlers)

    def reconfigure(self, password: Callable[[], str] | None = None, connect_ip: str | None = None) -> None:
        """New password and/or box address, taken into account at the next request (new session)."""
        self.logout()
        with self._lock:
            if password is not None:
                self._password = password
            self.connect_ip = connect_ip
            self._jar.clear()
            if not self._fixed_opener:
                self._opener = self._build_opener()
            self._logged_in = False

    def check_login(self) -> None:
        """Opens then closes a session: raises BboxError if the box refuses the password."""
        with self._lock:
            self.login()
        self.logout()

    # -- session ---------------------------------------------------------
    def _post(self, path: str, data: dict[str, str]) -> int:
        body = urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(self.base_url + path, data=body, method="POST")
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def login(self) -> None:
        status = self._post("/login", {"password": self._password(), "remember": "0"})
        if status != 200:
            self._logged_in = False
            raise BboxError(f"login refused (HTTP {status})")
        self._logged_in = True
        log.info("bbox session opened")

    def logout(self) -> None:
        with self._lock:
            if not self._logged_in:
                return
            # The box answers 411 when the POST has no body at all.
            status = self._post("/logout", {})
            self._logged_in = False
            self._jar.clear()
            log.info("bbox session closed (HTTP %s)", status)

    # -- reads -----------------------------------------------------------
    def get(self, path: str) -> Any:
        with self._lock:
            if not self._logged_in:
                self.login()
            for attempt in (1, 2):
                req = urllib.request.Request(self.base_url + path, method="GET")
                t0 = time.monotonic()
                try:
                    with self._opener.open(req, timeout=self.timeout) as r:
                        payload = r.read()
                    self.last_latency_s = time.monotonic() - t0
                    return json.loads(payload)
                except urllib.error.HTTPError as e:
                    if e.code == 401 and attempt == 1:
                        log.info("bbox session expired, logging in again")
                        self.login()
                        continue
                    raise BboxError(f"GET {path}: HTTP {e.code}") from e
            raise BboxError(f"GET {path}: unauthorized")

    # -- writes (parental control only) -----------------------------------
    def _put_form(self, path: str, data: dict[str, str]) -> int:
        """PUT form-urlencoded, as the box web UI does (with a ForceData header equal to the body)."""
        body = urllib.parse.urlencode(data)
        with self._lock:
            if not self._logged_in:
                self.login()
            for attempt in (1, 2):
                req = urllib.request.Request(
                    self.base_url + path, data=body.encode(), method="PUT",
                    headers={"Content-Type": "application/x-www-form-urlencoded", "ForceData": body})
                try:
                    with self._opener.open(req, timeout=self.timeout) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    if e.code == 401 and attempt == 1:
                        self.login()
                        continue
                    raise BboxError(f"PUT {path}: HTTP {e.code}") from e
            raise BboxError(f"PUT {path}: unauthorized")

    def set_host_control(self, mac: str, enable: bool) -> None:
        """enable=True puts the device under the box parental control (= cut, with the
        'all day' rule active); False frees it. Same request as the box UI button."""
        status = self._put_form("/parentalcontrol/hosts", {"enable": "1" if enable else "0", "macaddress": mac})
        if status != 200:
            raise BboxError(f"set_host_control: HTTP {status}")

    def scheduler(self) -> dict[str, Any]:
        return self.get("/parentalcontrol/scheduler")[0]["parentalcontrol"]["scheduler"]

    def hosts(self) -> list[dict[str, Any]]:
        data = self.get("/hosts")
        return data[0]["hosts"]["list"]

    def band_stats(self, band: str) -> dict[str, Any]:
        """band: '24' or '5'. Cumulative byte counters for the whole band."""
        data = self.get(f"/wireless/{band}/stats")
        return data[0]["wireless"]["ssid"]["stats"]

    def wireless_acl(self) -> dict[str, Any]:
        """Wi-Fi MAC filtering: {"enable": 0|1, "rules": [{"id", "enable", "macaddress"}]} (read only)."""
        return self.get("/wireless/acl")[0]["acl"]

    def lan_stats(self) -> dict[str, Any]:
        data = self.get("/lan/stats")
        return data[0]["lan"]["stats"]
