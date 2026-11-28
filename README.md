# UnifiedParentalControl

Home parental control on top of a **Bouygues Telecom Bbox** router. A small Python agent runs in Docker on a home server (NAS). It reads the box continuously, enforces per-device time profiles through the box's own access schedule, and drives game consoles through their vendors' parental-control services. A single web page shows activity and holds every setting: one place for the router, the Nintendo Switch, the PlayStation, the TV and the children's phones.

Internal names keep the project's first name, `pc-home` (Python package `pchome_agent`, image `pchome-agent`).

Status: personal project, in daily use at home. Version 0.20.0.

![Wi-Fi view](docs/screenshots/01-wifi.png)

See the **[user guide](docs/USER_GUIDE.md)** for a tour of every screen. A demo instance with made-up data runs without a box: `cd agent && PYTHONPATH=src:tests python ../docs/demo/demo_server.py`, then open http://127.0.0.1:8099/.

## Features

- **Devices**: inventory of Wi-Fi and Ethernet devices seen by the box, live throughput and volumes (Wi-Fi), nicknames.
- **Time profiles**: allowed time ranges per weekday, assigned to devices. The agent is the single source of truth and rewrites the box's access schedule. When enforcement is on, a device with no profile gets no Internet.
- **Protected devices**: MAC addresses that are never cut (your laptop, the NAS).
- **Nintendo Switch**: Blocked / Unblocked / +15 min to +3 h, through the Nintendo parental-control service (unofficial API, via [`pynintendoparental`](https://pypi.org/project/pynintendoparental/)). Back to Blocked when extra time ends and at midnight.
- **PlayStation 4**: Block / Unblock / +N minutes per child PSN account, through the Sony Family cloud service (unofficial API, via [`psnfamily`](https://pypi.org/project/psnfamily/)). The child must be signed in to PSN online; offline or local profiles cannot be controlled.
- **TV**: devices set as the TV follow their own profile; +30 min to +3 h opens Internet regardless of the profile, then back to it automatically, or at once with "back to planning".
- **Children's phones**: same as the TV, with one timer per phone (+30 min, +1 h, +2 h), each phone keeping its own profile.
- **Stop added time** on the Switch and the PS4 while a +N is running.
- **French / English** page: flag at the top right, language detected from the browser and remembered.
- **Usage view**: connection time per device (half a day to one week), Wi-Fi traffic when available (about 24 h), real play time and extra time granted on consoles.
- **Journal**: logins, changes and enforcement actions.
- The core agent uses the Python standard library only; console integrations are optional extras.

## How enforcement works

`ENFORCE` selects the mode:

| Value | Behaviour |
|---|---|
| `off` (default) | Computes what should be allowed, writes nothing |
| `dry` | Logs the writes it would make, writes nothing |
| `on` | Recomputes every 30 s and rewrites the box schedule every 60 s |

Before switching to `on`, set the box's parental schedule **once** to "everything off" (a 00:00-24:00 rule every day). As a safeguard, the agent writes nothing if it finds the box schedule in any other state. Run only one agent with `ENFORCE=on`.

## Repository layout

| Path | Content |
|---|---|
| `agent/` | Python agent: box client, collector, enforcer, console controls, SQLite store, HTTP API, single-page UI (`src/pchome_agent/web/index.html`), tests |
| `deploy/dockge/` | Docker Compose stack (`compose.yaml`) and its `.env.example`, for [Dockge](https://github.com/louislam/dockge) or plain `docker compose` |
| `api/openapi.yaml` | Early API contract (out of date, see Limitations) |
| `docs/` | User guide, screenshots, demo server |
| `android/` | Placeholder for a future Android app |
| `.env.example`, `run-local.sh` | Run the agent from a workstation without Docker |
| `data/`, `secrets/` | Local only, ignored by git |

## Deploy with Docker

```sh
cd agent
docker build -t pchome-agent:0.20.0 .
# if you build on another machine:
docker save pchome-agent:0.20.0 | gzip -1 | ssh <user>@<server> 'gunzip | docker load'
```

On the server:

```sh
mkdir -p /opt/stacks/pchome/data
cp deploy/dockge/compose.yaml /opt/stacks/pchome/
cp deploy/dockge/.env.example /opt/stacks/pchome/.env   # then edit it
cd /opt/stacks/pchome && docker compose up -d
```

Open `http://<server>:8091/`. The container uses host networking and must reach the box on the LAN.

## Configuration

Values in `.env` are **starting values**. The box, enforcement mode, protected devices and consoles can then be changed in the Settings tab; values saved there take precedence.

| Variable | Purpose |
|---|---|
| `BBOX_PASSWORD` | Box administration password (the box has no user name) |
| `BBOX_IP` | Box IPv4 address (example `192.168.1.254`) |
| `ENFORCE` | `off`, `dry` or `on` (see above) |
| `PROTECTED_MACS` | Comma-separated MACs that are never cut |
| `AUTH_USER`, `AUTH_PASSWORD` | Page login. With `AUTH_PASSWORD`, fixed password (user defaults to `parent`). With `AUTH_USER` only, the password is the date of the day (`DDMMYYYY`). With neither, the page is open to the whole LAN. Changing the password signs out existing sessions |
| `APP_TOKEN` | Optional bearer token for API clients |
| `NINTENDO_SESSION_TOKEN` | Nintendo session token, obtained with `docker exec -it pchome-agent python -m pchome_agent.nintendo_login` |
| `NINTENDO_MAC`, `NINTENDO_DEVICE_ID` | Console MAC(s); device id only if the account has several consoles |
| `PS4_MAC`, `PS4_UNLOCK_MIN` | Console MAC(s), and the daily limit set by Unblock (minutes, default 240). The Sony account is linked in Settings → PlayStation |
| `PCHOME_PORT` | Page port (default 8091) |
| `PUID`, `PGID` | Owner of the `data/` folder |
| `TIMEZONE` | Default `Europe/Paris` |

## Run locally (no Docker)

```sh
cp .env.example .env.local   # edit: box password, AUTH_USER/AUTH_PASSWORD, PROTECTED_MACS
./run-local.sh
```

Then open `http://127.0.0.1:8091/`. Stop with Ctrl+C; the box session is closed cleanly.

## Tests

```sh
cd agent && python3 -m pytest -q
```

Box responses used by the tests are real captures, anonymised (MACs, names, addresses).

## Security notes

- Plain HTTP, meant for a home LAN. For remote access, use a VPN (for example WireGuard) rather than exposing the port.
- Set `AUTH_PASSWORD`: without it, anyone who can open the page can change profiles and console settings.
- Repeated failed logins temporarily block the client address (best effort: concurrent attempts are not strictly counted).
- Logging out clears the browser cookie only; a copied session cookie stays valid until midnight unless `AUTH_PASSWORD` is changed.
- Credentials entered in Settings (box password, Nintendo and Sony tokens) are stored unencrypted in the SQLite database under `data/`: restrict access to that folder.

## Limitations

- Throughput figures from the box are not calibrated, and the box occasionally reports outliers.
- Per-device throughput is not available for Ethernet devices behind a switch.
- The Nintendo and Sony integrations rely on unofficial APIs and may break when the vendors change them.
- `api/openapi.yaml` describes an early version of the API and does not cover all current routes.
- Tested only with a Bbox (local API `https://mabbox.bytel.fr/api/v1`).
