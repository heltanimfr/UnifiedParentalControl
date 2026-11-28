# User guide

This guide walks through the web page of UnifiedParentalControl, tab by tab. The page is available in French and English (see [Language](#language)); screenshots show the French version, with labels quoted as they appear on screen and translated.

All screenshots come from the demo instance (`docs/demo/demo_server.py`): devices, names and figures are made up.

- [Before you start](#before-you-start)
- [Language](#language)
- [Daily use](#daily-use)
  - [Wi-Fi and Ethernet: the devices](#wi-fi-and-ethernet-the-devices)
  - [Giving extra time](#giving-extra-time)
  - [Temps: usage over time](#temps-usage-over-time)
- [Settings](#settings)
  - [Plannings: time profiles](#plannings-time-profiles)
  - [Box](#box)
  - [Switch](#switch)
  - [PS4](#ps4)
  - [TV](#tv)
  - [Téléphones: children's phones](#téléphones-childrens-phones)
  - [Journal](#journal)
- [How rules combine](#how-rules-combine)
- [Troubleshooting](#troubleshooting)

## Before you start

1. Deploy the agent (see the [README](../README.md#deploy-with-docker)) and open `http://<server>:8091/`.
2. Log in. With `AUTH_PASSWORD` set, use `AUTH_USER` (default `parent`) and that password. With `AUTH_USER` only, the password is today's date as `DDMMYYYY`.
3. In **Réglages → Box**, enter the box address and admin password, then choose **Simulation** first (nothing is written; the journal shows what would be done). Switch to **Active** once the result looks right.
4. Mark your own laptop and the server as **protected** (never cut).
5. Create your time profiles in **Réglages → Plannings** and assign them to devices.

The badge at the top right sums up the agent state: **Plannings appliqués** (profiles applied), simulation, or stopped.

## Language

The flag at the top right shows the current language (**FR** or **EN**); click it to switch. The page changes at once, without reloading, and the choice is remembered in the browser. On the first visit the language follows the browser: French if it is set to French, English otherwise.

Names you give (device nicknames, schedule names) are never translated. Most messages coming from the agent (journal, errors) are translated too; a rare one may stay in French.

![English version](screenshots/30-en-wifi.png)

## Daily use

### Wi-Fi and Ethernet: the devices

![Wi-Fi view](screenshots/01-wifi.png)

Each card is one device seen by the box:

- **Name**: click the pencil to give it a nickname (kept by the agent, not by the box). The box host name stays visible next to it.
- **Facts**: link (Wi-Fi band and signal, or Ethernet port and speed) and IP address.
- **Traffic** (Wi-Fi only): volume over the chosen window (**Maintenant**, 5 min, 15 min, 30 min, 1 h). Sort by **Nom** (name) or **Débit** (throughput).
- **Profile menu**: the time profile of the device. Changing it applies at once.
- **State badge**: **Internet autorisé** (allowed) or **Internet coupé** (cut), with the time of the next change. *(temps ajouté)* means extra time is running; *(console)* means the console rule decides.
- **Box state** (right): what the box currently does. **à appliquer** (to apply) means the agent will write it at its next pass (within a minute).

Disconnected devices are folded under **Déconnectés** at the bottom.

![Ethernet view](screenshots/02-ethernet.png)

The Ethernet view works the same way. The box does not measure traffic per Ethernet device, so there is no volume or throughput sort there.

On a phone, the page stacks the same information:

<img src="screenshots/20-mobile-wifi.png" alt="Wi-Fi view on a phone" width="320">

### Giving extra time

Devices declared as a console, the TV or a child's phone get a second menu on their card.

| Device | Menu choices | When the time is over |
|---|---|---|
| Nintendo Switch | **Bloquer** (block), **Débloquer** (unblock: Internet follows the profile), **+15 min** to **+3 h** | back to **Bloquée** (blocked), also at midnight |
| PlayStation | **Bloquer** (play time 0 and sign-out), **Débloquer** (daily allowance, 4 h by default), **+30 min** to **+2 h** for today | Sony stops play when today's allowance is used |
| TV | **+30 min** to **+3 h** | back to the TV profile |
| Child's phone | **+30 min**, **+1 h**, **+2 h**, one timer per phone | back to the phone's own profile |

Added time adds up: **+1 h** while 20 minutes are left gives 1 h 20.

To end it early:

- TV and phones: **Revenir au planning … maintenant** (back to the profile now).
- Switch and PlayStation: **Arrêter le temps ajouté** (stop added time). The Switch goes back to blocked; the PlayStation goes back to blocked, or to its daily allowance if it was unblocked before the +N.

These choices only appear while extra time is running.

Note: when Internet comes back, some apps take a while to reconnect. Restarting the app usually helps.

### Temps: usage over time

![Usage view](screenshots/03-usage.png)

- Window: **½ journée** (half a day), **1 jour**, **2 jours**, **1 semaine**.
- Top tiles: devices followed, Wi-Fi traffic, and the total extra time granted (consoles, TV, phones).
- Consoles: real play time today and the extra time granted.
- Devices: **connection time** (time present on the network), with Wi-Fi traffic when known (about the last 24 h). Devices on **Pas de restriction** are left out.

Connection time is not screen time: a phone in a pocket on Wi-Fi counts as connected.

## Settings

### Plannings: time profiles

![Profiles](screenshots/04-settings-plannings.png)

A profile is a set of time ranges per weekday when Internet is allowed (green). Two profiles are fixed:

- **Pas de restriction** (no restriction): never cut. Protected devices always use it.
- **Pas d'internet** (no Internet): always cut. It is the **default**: a new or unknown device gets no Internet until you assign it a profile.

**Nouveau planning** creates a profile; **Modifier** edits ranges, **Supprimer** deletes it (its devices fall back to the default).

### Box

![Box settings](screenshots/05-settings-box.png)

- **Connexion à la box**: address and admin password. The login is tested before saving; the password is never shown again.
- **Application des plannings**: **Arrêtée** (stopped, computes only), **Simulation** (logs what it would write), **Active** (writes the box schedule every minute).
- **Appareils protégés**: devices that are never cut (your laptop, the server).

A badge **depuis le .env** means the value still comes from the server configuration; once saved here, the page value wins.

### Switch

![Switch settings](screenshots/06-settings-switch.png)

Click **Se connecter** (log in) and sign in with the parent account used by the *Nintendo Switch Parental Controls* app, then paste back the link as asked. Choose the console and tick its network card(s) (docked and handheld can show up as two devices).

### PS4

![PlayStation settings](screenshots/07-settings-ps4.png)

1. Sign in to playstation.com with the **family manager** account.
2. In the same browser, open the link shown on the page and copy the `npsso` value (64 characters).
3. Paste it and click **Connecter PSN**, then pick the child account.
4. Tick the console's network card(s) so its card shows the menu.

The child must play **signed in to PSN and online**: offline or local profiles cannot be controlled. A change made in the Sony app is overwritten by the agent.

### TV

![TV settings](screenshots/08-settings-tv.png)

Tick the TV's network card(s) (a streaming box often shows up twice, Wi-Fi and Ethernet: tick both) and choose the TV profile. The profile is applied to the ticked devices.

### Téléphones: children's phones

![Phones settings](screenshots/09-settings-phones.png)

Tick the children's phones and click **Enregistrer** (save). Each phone keeps its own profile; the card then shows the extra-time menu. Protected devices, the TV and consoles are not offered.

### Journal

![Journal](screenshots/10-settings-journal.png)

Everything the agent did: logins, settings, console commands, extra time, box writes. Filter by source; **réécritures de routine** shows the every-minute box rewrites too.

## How rules combine

For each device, in this order:

1. **Protected** device: always allowed.
2. **Extra time** running (TV, phone, Switch +N): allowed until it ends.
3. **Switch** blocked: cut.
4. Otherwise, the device's **profile** decides; no profile means **Pas d'internet**.

The PlayStation is not cut at the box: Sony enforces its limit, and the console must stay online for that.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Badge not green, **box : … à appliquer** never clears | **Réglages → Box**: mode is **Active**, box reachable. The agent writes nothing if the box's own parental schedule is not "everything off" (see the README). |
| A new device has no Internet | Expected: assign it a profile. |
| Switch commands stay "Envoi en cours" | The console must be online to receive them; the agent keeps its Internet open while waiting. |
| PlayStation shows **PSN à reconnecter** | Paste a new `npsso` in **Réglages → PS4**. |
| Extra time given but an app still offline | Restart the app; some apps reconnect slowly. |
