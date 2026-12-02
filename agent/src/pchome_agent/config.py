"""Configuration read from environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _read_line(path: str, line: int) -> str:
    lines = Path(path).expanduser().read_text(encoding="utf-8").splitlines()
    if not 1 <= line <= len(lines):
        raise ValueError(f"{path}: line {line} not found")
    value = lines[line - 1].strip()
    if not value:
        raise ValueError(f"{path}: line {line} is empty")
    return value


@dataclass(frozen=True)
class Config:
    bbox_url: str
    bbox_password_file: str
    bbox_password_line: int
    app_token_file: str | None
    db_path: str
    listen_host: str
    listen_port: int
    poll_hosts_s: float
    poll_stats_s: float
    raw_retention_h: float
    protected_macs: frozenset[str] = frozenset()
    timezone: str = "Europe/Paris"
    enforce: str = "off"          # off | dry | on
    bbox_password_env: str | None = None   # BBOX_PASSWORD (Docker / Dockge), takes precedence over the file
    app_token_env: str | None = None       # APP_TOKEN, takes precedence over APP_TOKEN_FILE
    auth_user: str | None = None                # AUTH_USER: login of the page ("parent" if only AUTH_PASSWORD is set)
    auth_password: str | None = None            # AUTH_PASSWORD; unset with AUTH_USER set = password of the day (DDMMYYYY)
    bbox_ip: str | None = None                  # BBOX_IP: connect to this address (certificate still checked)
    nintendo_session_token: str | None = None   # NINTENDO_SESSION_TOKEN (python -m pchome_agent.nintendo_login)
    nintendo_macs: frozenset[str] = frozenset() # NINTENDO_MAC: the console's MAC(s) (Wi-Fi, dock), comma-separated
    nintendo_device_id: str | None = None       # NINTENDO_DEVICE_ID: only needed with several consoles
    ps4_macs: frozenset[str] = frozenset()      # PS4_MAC: the console's MAC(s), only to show the controls on its card
    ps4_unlock_min: int = 240                   # PS4_UNLOCK_MIN: daily limit (minutes) for « Débloquer » (default 4 h)
    familylink_url: str | None = None           # FAMILYLINK_URL: login service of Family Link (http://<nas>:8099)
    familylink_api_key: str | None = None       # FAMILYLINK_API_KEY: its API key (secret, the page can set it too)
    familylink_google_api_key: str | None = None  # FAMILYLINK_GOOGLE_API_KEY: public key of the Family Link web app
    fl_wifi_open_delay_s: int = 60              # FL_WIFI_OPEN_DELAY_S: Wi-Fi opened, Family Link bonus that much later
    fl_wifi_block_delay_s: int = 120            # FL_WIFI_BLOCK_DELAY_S: Family Link lock confirmed, Wi-Fi cut that much later
    # FL_WIFI: familylink = a phone's Wi-Fi is never cut while Family Link is reliable (the box follows the
    # planning only as a backstop); planning = the Wi-Fi follows the planning (0.23.2 sequence)
    fl_wifi: str = "familylink"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        return cls(
            bbox_url=e.get("BBOX_URL", "https://mabbox.bytel.fr/api/v1").rstrip("/"),
            bbox_password_file=e.get("BBOX_PASSWORD_FILE", "/run/secrets/bbox_password"),
            bbox_password_line=int(e.get("BBOX_PASSWORD_LINE", "1")),
            app_token_file=e.get("APP_TOKEN_FILE") or None,
            db_path=e.get("DB_PATH", "/data/pchome.sqlite"),
            listen_host=e.get("LISTEN_HOST", "0.0.0.0"),
            listen_port=int(e.get("LISTEN_PORT", "8080")),
            poll_hosts_s=float(e.get("POLL_HOSTS_S", "10")),
            poll_stats_s=float(e.get("POLL_STATS_S", "60")),
            raw_retention_h=float(e.get("RAW_RETENTION_H", "24")),
            protected_macs=frozenset(m.strip().lower() for m in e.get("PROTECTED_MACS", "").split(",") if m.strip()),
            timezone=e.get("TIMEZONE", "Europe/Paris"),
            enforce=e.get("ENFORCE", "off").strip().lower(),
            bbox_password_env=e.get("BBOX_PASSWORD") or None,
            app_token_env=e.get("APP_TOKEN") or None,
            bbox_ip=(e.get("BBOX_IP") or "").strip() or None,
            auth_user=(e.get("AUTH_USER") or "").strip() or None,
            auth_password=e.get("AUTH_PASSWORD") or None,
            nintendo_session_token=(e.get("NINTENDO_SESSION_TOKEN") or "").strip() or None,
            nintendo_macs=frozenset(m.strip().lower() for m in e.get("NINTENDO_MAC", "").split(",") if m.strip()),
            nintendo_device_id=(e.get("NINTENDO_DEVICE_ID") or "").strip() or None,
            ps4_macs=frozenset(m.strip().lower() for m in e.get("PS4_MAC", "").split(",") if m.strip()),
            ps4_unlock_min=int(e.get("PS4_UNLOCK_MIN", "240")),
            familylink_url=(e.get("FAMILYLINK_URL") or "").strip().rstrip("/") or None,
            familylink_api_key=(e.get("FAMILYLINK_API_KEY") or "").strip() or None,
            familylink_google_api_key=(e.get("FAMILYLINK_GOOGLE_API_KEY") or "").strip() or None,
            fl_wifi_open_delay_s=int(e.get("FL_WIFI_OPEN_DELAY_S", "60")),
            fl_wifi_block_delay_s=int(e.get("FL_WIFI_BLOCK_DELAY_S", "120")),
            fl_wifi="planning" if (e.get("FL_WIFI") or "").strip().lower() == "planning" else "familylink",
        )

    def bbox_password(self) -> str:
        if self.bbox_password_env:
            return self.bbox_password_env
        return _read_line(self.bbox_password_file, self.bbox_password_line)

    def app_token(self) -> str | None:
        if self.app_token_env:
            return self.app_token_env.strip()
        if not self.app_token_file:
            return None
        p = Path(self.app_token_file).expanduser()
        if not p.exists():
            return None
        return _read_line(str(p), 1)
