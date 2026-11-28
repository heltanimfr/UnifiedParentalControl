"""Entry point: python -m pchome_agent"""
from __future__ import annotations

import logging
import signal
import threading

from .api import Ctx, make_handler, serve
from .bbox.client import BboxClient
from .collector import Collector
from .config import Config
from .enforcer import Enforcer
from .auth import PasswordAuth
from .runtime import Runtime
from .store.db import Store


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config.from_env()
    store = Store(cfg.db_path)
    client = BboxClient(cfg.bbox_url, lambda: "")          # password and address set by Runtime
    collector = Collector(client, store, cfg.poll_hosts_s, cfg.poll_stats_s, cfg.raw_retention_h)
    token = cfg.app_token()
    # AUTH_PASSWORD -> fixed password; only AUTH_USER -> password = date of the day; neither -> open page
    auth = (PasswordAuth(cfg.auth_user or "parent", cfg.auth_password, cfg.timezone, store)
            if cfg.auth_password or cfg.auth_user else None)
    if not token and auth is None:
        logging.warning("no app token and no login: the API is open to the whole home network")
    elif auth is not None:
        logging.info("login required for the page (user %s, password %s)", auth.user,
                     "= date of the day" if auth.daily else "from AUTH_PASSWORD")
    ctx = Ctx(cfg.protected_macs, cfg.timezone)
    enforcer = Enforcer(client, store, cfg.protected_macs, ctx.now, mode="off")
    try:
        from .nintendo import NintendoManager
        nintendo = NintendoManager(cfg.timezone)
    except Exception as e:                       # library missing outside the Docker image
        logging.warning("Nintendo support unavailable: %s", e)
        nintendo = None
    try:
        from .ps4 import PS4Manager
        ps4 = PS4Manager(cfg.timezone, cfg.ps4_unlock_min)
    except Exception as e:                       # library missing outside the Docker image
        logging.warning("PS4 support unavailable: %s", e)
        ps4 = None
    from .familylink import FamilyLinkManager      # read + lock/unlock/bonus (0.23), standard library only
    familylink = FamilyLinkManager(cfg.timezone)
    runtime = Runtime(cfg, store, client, ctx, enforcer, nintendo, ps4, familylink)
    runtime.apply_all()
    logging.info("enforcement mode: %s", enforcer.mode)
    if not ctx.protected:
        logging.warning("no protected device")
    httpd = serve(cfg.listen_host, cfg.listen_port,
                  make_handler(store, collector, token, cfg.poll_hosts_s, ctx, enforcer, runtime=runtime,
                               auth=auth))

    t_col = threading.Thread(target=collector.run, name="collector", daemon=True)
    t_api = threading.Thread(target=httpd.serve_forever, name="api", daemon=True)
    t_enf = threading.Thread(target=enforcer.run, name="enforcer", daemon=True)
    t_eq = threading.Thread(target=runtime.run_sync, name="equipment", daemon=True)
    stop = threading.Event()

    def _stop(*_):
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    t_col.start()
    t_api.start()
    stop.wait(15)                  # let the collector fill the box state first
    if not stop.is_set():
        t_enf.start()              # always running: the mode can change from the page
        t_eq.start()               # platform writes (Nintendo, PS4, Family Link) from the equipment's state
    stop.wait()
    enforcer.stop()
    runtime.stop_sync()
    collector.stop()
    if nintendo:
        nintendo.apply(None, None)
    if ps4:
        ps4.shutdown()
    familylink.shutdown()
    httpd.shutdown()
    t_col.join(timeout=10)
    client.logout()


if __name__ == "__main__":
    main()
