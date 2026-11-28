"""Host record as returned by GET /api/v1/hosts, reduced to what the app needs."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


def fix_text(s: str | None) -> str:
    """The box sends UTF-8 text that reads as Latin-1 ("GÃ©nÃ©rique")."""
    if not s:
        return ""
    try:
        return s.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return s


def _int(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class Host:
    mac: str
    box_id: int
    hostname: str
    ip: str
    link: str            # "Ethernet", "Wifi 2.4", "Wifi 5", "Wifi 6", "Wifi MLO", ...
    active: bool
    device_type: str
    manufacturer: str
    band: str | None
    rssi: int | None
    link_rate: int | None
    tx_usage: int        # instantaneous, unit not yet calibrated
    rx_usage: int
    parental_enable: bool
    parental_status: str
    eth_port: int | None = None      # physical port of the box (several devices behind a switch share one)
    eth_speed: int | None = None     # Mbit/s

    @property
    def is_wifi(self) -> bool:
        return self.link.lower().startswith("wifi")

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["is_wifi"] = self.is_wifi
        return d

    @classmethod
    def from_api(cls, h: dict[str, Any]) -> "Host":
        w = h.get("wireless") or {}
        eth = h.get("ethernet") or {}
        info = h.get("informations") or {}
        pc = h.get("parentalcontrol") or {}
        link = h.get("link") or ""
        wifi = link.lower().startswith("wifi")
        return cls(
            mac=(h.get("macaddress") or "").lower(),
            box_id=_int(h.get("id")),
            hostname=fix_text(h.get("hostname")),
            ip=h.get("ipaddress") or "",
            link=link,
            active=bool(_int(h.get("active"))),
            device_type=fix_text(info.get("type")),
            manufacturer=fix_text(info.get("manufacturer")),
            band=str(w.get("band")) if wifi and w.get("band") is not None else None,
            rssi=_int(w.get("rssi0")) if wifi else None,
            link_rate=_int(w.get("rate")) if wifi else None,
            tx_usage=_int(w.get("txUsage")) if wifi else 0,
            rx_usage=_int(w.get("rxUsage")) if wifi else 0,
            parental_enable=bool(_int(pc.get("enable"))),
            parental_status=pc.get("status") or "",
            eth_port=(_int(eth.get("physicalport")) or None) if not wifi else None,
            eth_speed=(_int(eth.get("speed")) or None) if not wifi else None,
        )
