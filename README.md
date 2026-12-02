# UnifiedParentalControl

Home parental control on top of a **Bouygues Telecom Bbox** router. A small Python agent runs in Docker on a home server (NAS). It reads the box continuously, enforces per-device time profiles through the box's own access schedule, and drives game consoles through their vendors' parental-control services. A single web page shows activity and holds every setting: one place for the router, the Nintendo Switch, the PlayStation, the TV and the children's phones.

Internal names keep the project's first name, `pc-home` (Python package `pchome_agent`, image `pchome-agent`).

Status: personal project, in daily use at home. Version 0.23.8.

![Wi-Fi view](docs/screenshots/01-wifi.png)

See the **[user guide](docs/USER_GUIDE.md)** for a tour of every screen. A demo instance with made-up data runs without a box: `cd agent && PYTHONPATH=src:tests python ../docs/demo/demo_server.py`, then open http://127.0.0.1:8099/.

## Features

- **Devices**: inventory of Wi-Fi and Ethernet devices seen by the box, live throughput and volumes (Wi-Fi), nicknames.
- **Time profiles**: allowed time ranges per weekday, assigned to devices. The agent is the single source of truth and rewrites the box's access schedule. When enforcement is on, a device with no profile gets no Internet.
- **Protected devices**: MAC addresses that are never cut (your laptop, the NAS).
- **Equipment** (0.21): one model for the Switch, the PS4, the TV and the children's phones. An equipment groups one or more network devices (e.g. a console's Wi-Fi and dock, a phone's random and MLO MACs), an optional platform driver and a profile. One rule: **allowed = extra time running OR profile open now**, applied to every MAC (box) and to the platform. "+15 min" to "+3 h" opens it until a clock time (added to the time running, goes on after midnight), then the profile takes over again; "back to planning" stops it at once. The old Blocked / Unblocked console modes are replaced by the profiles "No Internet" / "No restriction" or your own.
- **Nintendo Switch** platform: allowed = no daily limit, blocked = limit 0 with suspension, through the Nintendo parental-control service (unofficial API, via [`pynintendoparental`](https://pypi.org/project/pynintendoparental/)).
- **PlayStation 4** platform: allowed = daily limit `PS4_UNLOCK_MIN` (4 h), blocked = limit 0 + forced sign-out, per child PSN account through the Sony Family cloud service (unofficial API, via [`psnfamily`](https://pypi.org/project/psnfamily/)). Its Wi-Fi is never cut (it must stay online to get the block). The child must be signed in to PSN online; offline or local profiles cannot be controlled.
- **Family Link** platform (read 0.22, **write 0.23.1**): a child's Android phone follows the same rule as any equipment, and **pc-home overrides whatever Family Link holds** (bedtime, daily limit, school time, locks and bonuses given from the app). Allowed (extra time running or schedule open) = a Family Link **bonus** up to the end of the allowed range (24 h at most, renewed), the locks cancelled; blocked = every bonus and unlock cancelled (any author), then **locked**. Each write is confirmed by its own record in the day's overrides (`GET timeLimit`), never by the « locked » state derived from the reading (a bedtime hides the phone's real state); every 15 min the day's overrides are checked and the state written again if something else holds the phone. An unconfirmed write is retried after 5, 15, then 60 min; each write is journaled (action, override id, cancellations, confirmation). Nothing is written with `ENFORCE=off` (`dry` journals what it would write). Wi-Fi and Family Link go in sequence (0.23.2): when allowed, the Wi-Fi opens first and the bonus follows `FL_WIFI_OPEN_DELAY_S` (60 s) later; when blocked, the lock goes first and the Wi-Fi is cut `FL_WIFI_BLOCK_DELAY_S` (120 s) after its confirmation (or after the start of the blocked range if the lock fails), so the phone is online to receive it. The card shows the wanted and the read state (locked or not and why, bonus until HH:MM, screen time). Google is reached with the web session of a dedicated parent Google account kept by a separate login service (the `familylink-auth` container of [HAFamilyLink](https://github.com/noiwid/HAFamilyLink), MIT; our own small client follows its API notes); the only Google POSTs are `timeLimitOverrides:batchCreate` and `timeLimitOverride/{id}?$httpMethod=DELETE` (explicit allow list). The phone's Wi-Fi follows its profile and extra time. Set `FAMILYLINK_URL` / `FAMILYLINK_API_KEY` (or Settings → Family Link) and `FAMILYLINK_GOOGLE_API_KEY`; the phone's MAC(s) are matched to the Family Link device by hand.
- The page reloads itself when the agent version changes (0.23.3, `X-Pchome-Version` header), except while a settings form is open, so a tab left open across an upgrade does not keep the old page code.
- An equipment blocked while its Internet access stays open (PS4 always, a phone while it receives the lock) shows « Play blocked » / « Phone locked » instead of « Internet allowed »; the PS4 card reads « box: never cut » (0.23.5).
- **Family Link first** (0.23.6, `FL_WIFI=familylink`, default): a phone's Wi-Fi is never cut, so Google always reaches it; the box cuts it by its schedule only as a backstop while Family Link is not reliable (not configured, session expired, refused or failed reading, lock unconfirmed for 15 min). The Wi-Fi view lists every equipment with a Wi-Fi network device first, always with its controls, connected or not.
- A Family Link phone whose Wi-Fi is never cut shows « Temps d'écran autorisé » (screen time allowed) instead of « Internet autorisé » (0.23.7; page crash fixed in 0.23.8).
- Family Link, 0.23.6: changing an equipment's schedule while its Family Link state already holds (same end of bonus, or still blocked) writes nothing to Google; the card shows the new state right after a write (the reading is repeated at once); cancelled override ids, the « lock not listed » mode and the Wi-Fi / Family Link sequence phases are kept in the database, so a restart neither writes again nor waits again; a lock written again while the phone's Wi-Fi is cut reopens the Wi-Fi first (lock 60 s later, Wi-Fi cut 120 s after its confirmation), so a phone without mobile data gets it, and the cap of 3 rewrites of a missing lock is per day; the card says « Family Link chez Google » (the state Google holds) instead of « lu »; the Wi-Fi cut and the bonus after the Wi-Fi start at their deadline instead of at the next 30 s round; `api/openapi.yaml` brought up to date.
- Platform writes only on state changes, "blocked" re-asserted when the platform reads otherwise; when a platform is down or its state unknown, nothing is written to it, the Wi-Fi still follows the profile and the error shows on the card.
- **French / English** page: flag at the top right, language detected from the browser and remembered.
- **Usage view**: connection time per device (half a day to one week), Wi-Fi traffic when available (about 24 h), real play time and extra time granted per equipment.
- **Journal**: logins, changes and enforcement actions.
- The core agent uses the Python standard library only; console integrations are optional extras.

## How enforcement works

`ENFORCE` selects the mode:

| Value | Behaviour |
|---|---|
| `off` (default) | Computes what should be allowed, writes nothing |
| `dry` | Logs the writes it would make, writes nothing |
| `on` | Recomputes every 30 s and rewrites the box schedule every 60 s |

`ENFORCE` also governs the writes to the consoles' platforms (Nintendo, Sony) since 0.21: `off` writes nothing to them, `dry` logs what it would write, `on` writes. A test or demo instance started on a copy of the real database therefore never drives the real consoles unless it is set to `on`.

Before switching to `on`, set the box's parental schedule **once** to "everything off" (a 00:00-24:00 rule every day). As a safeguard, the agent writes nothing if it finds the box schedule in any other state. Run only one agent with `ENFORCE=on`.

## Repository layout

| Path | Content |
|---|---|
| `agent/` | Python agent: box client, collector, enforcer, console controls, SQLite store, HTTP API, single-page UI (`src/pchome_agent/web/index.html`), tests |
| `deploy/dockge/` | Docker Compose stack (`compose.yaml`) and its `.env.example`, for [Dockge](https://github.com/louislam/dockge) or plain `docker compose` |
| `api/openapi.yaml` | API contract (routes of `api.py`, 0.23.6) |
| `docs/` | User guide, screenshots, demo server |
| `android/` | Placeholder for a future Android app |
| `.env.example`, `run-local.sh` | Run the agent from a workstation without Docker |
| `data/`, `secrets/` | Local only, ignored by git |

## Deploy with Docker

```sh
cd agent
docker build -t pchome-agent:0.23.8 .
# if you build on another machine:
docker save pchome-agent:0.23.8 | gzip -1 | ssh <user>@<server> 'gunzip | docker load'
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
| `NINTENDO_MAC`, `NINTENDO_DEVICE_ID` | Console MAC(s), only used once to create the Switch equipment at the first start of 0.21 (then edited in Settings → Equipment); device id only if the account has several consoles |
| `PS4_MAC`, `PS4_UNLOCK_MIN` | Console MAC(s), same as `NINTENDO_MAC`; daily limit when the PS4 is allowed (minutes, default 240). The Sony account is linked in Settings → PS4 |
| `FAMILYLINK_URL`, `FAMILYLINK_API_KEY` | Family Link login service (e.g. `http://<server>:8099`) and its API key (secret); also set in Settings → Family Link, where the key is never shown again. The key stays on the server: « Sign in to Google » makes the agent call the service's `/api/auth/start`, the page only opens its noVNC screen (port 6080, always `http://` on the service's host: a service put behind https still gets an http noVNC link). Starting the sign-in is refused while the page is open without `AUTH_PASSWORD` or `APP_TOKEN` |
| `FL_WIFI` | `familylink` (default): a Family Link phone's Wi-Fi is never cut, the box follows the schedule only as a backstop when Family Link is not reliable; `planning`: the Wi-Fi follows the schedule (0.23.2 sequence) |
| `FL_WIFI_OPEN_DELAY_S`, `FL_WIFI_BLOCK_DELAY_S` | Family Link phone, sequence mode or backstop: seconds between opening the Wi-Fi and the bonus (60), and between the confirmed lock and cutting the Wi-Fi (120) |
| `FAMILYLINK_GOOGLE_API_KEY` | Public key of the Family Link web app, sent by every browser as the `X-Goog-Api-Key` header of the calls to `kidsmanagement-pa.clients6.google.com` (see the browser's developer tools on familylink.google.com, or HAFamilyLink's `client/api.py`). Not stored in this repository; empty = Family Link reading disabled |
| `PCHOME_PORT` | Page port (default 8091) |
| `PUID`, `PGID` | Owner of the `data/` folder |
| `TIMEZONE` | Default `Europe/Paris` |

## Rolling back from 0.21 to 0.20.1

0.21 migrates the database once at start-up (equipment tables, keys `equipment_schema` and `equipment_legacy`); it keeps every 0.20 setting untouched, so 0.20.1 still runs on the migrated database. What changed under 0.21 is **lost** on the way back: the equipment and their profiles, extra time granted in 0.21, grouped MACs, and the state written to the consoles. To roll back:

1. Back up the database (`pchome.sqlite`), then deploy the 0.20.1 image (`PCHOME_VERSION=0.20.1`).
2. On the Switch and PS4 cards, choose **Bloquer** (or **Débloquer**) again: 0.20 finds its last 0.20 mode, which may not match what 0.21 wrote to Nintendo or Sony.
3. Check **Réglages → TV** and **Téléphones**: they show their 0.20 values.

Going forward again to 0.21 after a rollback: 0.21 remembers the state it last wrote to each console, not what 0.20.1 wrote meanwhile. Open **Réglages → Équipements** and save the Switch and PS4 equipment once (or give and cancel a +N): their state is then written again. Going forward again to 0.21 does not migrate twice: the equipment saved in 0.21 are found as they were, and changes made meanwhile in 0.20.1 (TV, phones, console modes) are not carried over.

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
- Tested only with a Bbox (local API `https://mabbox.bytel.fr/api/v1`).
