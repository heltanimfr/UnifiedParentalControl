# User guide

This guide walks through the web page of UnifiedParentalControl, tab by tab. The page is available in French and English (see [Language](#language)); screenshots show the French version, with labels quoted as they appear on screen and translated.

All screenshots come from the demo instance (`docs/demo/demo_server.py`): devices, names and figures are made up. They were taken with version 0.20; since 0.21 the consoles, the TV and the phones share one control (see [Equipment](#équipements-equipment)), so the menus on the cards differ slightly from the pictures.

- [Before you start](#before-you-start)
- [Language](#language)
- [Daily use](#daily-use)
  - [Wi-Fi and Ethernet: the devices](#wi-fi-and-ethernet-the-devices)
  - [Giving extra time](#giving-extra-time)
  - [Temps: usage over time](#temps-usage-over-time)
- [Settings](#settings)
  - [Plannings: time profiles](#plannings-time-profiles)
  - [Box](#box)
  - [Équipements: equipment](#équipements-equipment)
  - [Switch](#switch)
  - [PS4](#ps4)
  - [Journal](#journal)
- [How rules combine](#how-rules-combine)
- [Troubleshooting](#troubleshooting)

## Before you start

1. Deploy the agent (see the [README](../README.md#deploy-with-docker)) and open `http://<server>:8091/`.
2. Log in. With `AUTH_PASSWORD` set, use `AUTH_USER` (default `parent`) and that password. With `AUTH_USER` only, the password is today's date as `DDMMYYYY`.
3. In **Réglages → Box**, enter the box address and admin password, then choose **Simulation** first (nothing is written; the journal shows what would be done). Switch to **Active** once the result looks right.
4. Mark your own laptop and the server as **protected** (never cut).
5. Create your time profiles in **Réglages → Plannings** and assign them to devices.
6. Declare what the children use (Switch, PS4, TV, phones) in **Réglages → Équipements**.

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
- **State badge**: **Internet autorisé** (allowed) or **Internet coupé** (cut), with the time of the next change. *(temps additionnel)* means extra time is running. On a device of an equipment, hover the badge to see the rule (equipment, profile or extra time).
- **Box state** (right): what the box currently does. **à appliquer** (to apply) means the agent will write it at its next pass (within a minute).

Disconnected devices are folded under **Déconnectés** at the bottom.

![Ethernet view](screenshots/02-ethernet.png)

The Ethernet view works the same way. The box does not measure traffic per Ethernet device, so there is no volume or throughput sort there.

On a phone, the page stacks the same information:

<img src="screenshots/20-mobile-wifi.png" alt="Wi-Fi view on a phone" width="320">

### Giving extra time

Every device of an **equipment** (a console, the TV, a child's phone, see [Équipements](#équipements-equipment)) shows the equipment's name and the same menu on its card, whatever its kind:

- the menu is labelled **Temps additionnel** (extra time) when no extra time runs, and **Temps additionnel jusqu'à HH:MM** while it runs; the profile in force is shown in the profile menu next to it;
- **+15 min**, **+30 min**, **+1 h**, **+2 h**, **+3 h**: allowed until a clock time. Added time adds up: **+1 h** while 20 minutes are left gives 1 h 20. It goes on after midnight until its end;
- **Revenir au planning … maintenant** (back to the profile now): only while extra time is running.

One rule for everything: **allowed = extra time running OR profile open now**. It is applied to **all** the network devices of the equipment (box) and to its platform:

| Platform | Allowed | Blocked |
|---|---|---|
| Nintendo Switch | no daily limit | daily limit 0, game suspended |
| PlayStation 4 | daily limit of 4 h (`PS4_UNLOCK_MIN`) | limit 0 and forced sign-out |
| none (TV, phone) | Internet only | Internet only |

A **+N** always opens the platform again, even if the agent believes it already open: on the PlayStation, today's allowance becomes the time already played plus the time left on the timer (so +1 h after 4 h of play gives one more hour, and a +N on a blocked console does not sign the child out at once); it is written again after midnight while the timer runs. On the Switch there is no daily limit during the timer; a limit set meanwhile in the Nintendo app is undone.

When the extra time ends, the profile takes over again by itself (within 30 s). The former **Bloquer** / **Débloquer** of the consoles are now profiles: choose **Pas d'internet** (always blocked), **Pas de restriction** (always allowed) or one of your profiles in the profile menu of the card.

Under the menu, consoles show the platform state: play allowed or blocked, time played today, and errors. If the platform is unreachable (Nintendo or PSN down, session expired), nothing is sent to it, the error shows in red, and the Wi-Fi still follows the profile. The PlayStation's Wi-Fi is never cut: it must stay online to receive Sony's block.

Note: when Internet comes back, some apps take a while to reconnect. Restarting the app usually helps.

### Temps: usage over time

![Usage view](screenshots/03-usage.png)

- Window: **½ journée** (half a day), **1 jour**, **2 jours**, **1 semaine**.
- Top tiles: devices followed, Wi-Fi traffic, and the total extra time granted.
- Equipment: one card each, with the real play time today (consoles), the current profile or extra time, and the extra time granted over the window.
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

### Équipements: equipment

An **equipment** is what a child uses. It has:

- a **name**;
- one or more **network devices** (a console's Wi-Fi and dock; a phone's random MAC and MLO MAC; a streaming box on Wi-Fi and Ethernet): tick all of them, they always follow the same rule;
- a **platform**: **Nintendo Switch**, **PlayStation 4**, or **aucune** (none) for a TV or a phone. There is at most one Switch and one PS4 equipment;
- a **profile**.

**Nouvel équipement** adds one; **Enregistrer** saves, **Supprimer** deletes it (its devices go back to their own profile; a console is blocked first when the agent can reach it, otherwise it keeps its last state). A network device belongs to one equipment only. Every device of the PlayStation 4 equipment keeps Internet at all times: tick only the console there.

To go back to version 0.20.1, see the README (what was changed in 0.21 is lost). Protected devices and devices already in another equipment are not offered.

On the first start of 0.21, the agent creates the equipment from the former settings: the Switch (all its network devices) and the PS4 with the profile **Pas d'internet** if they were blocked, **Pas de restriction** if unblocked, and a running +N becomes extra time until its end; the TV and each phone keep their profile and extra time.

### Switch

![Switch settings](screenshots/06-settings-switch.png)

Click **Se connecter** (log in) and sign in with the parent account used by the *Nintendo Switch Parental Controls* app, then paste back the link as asked. If the account has several consoles, choose the one to control. The console's network devices and profile are set in its equipment.

### PS4

![PlayStation settings](screenshots/07-settings-ps4.png)

1. Sign in to playstation.com with the **family manager** account.
2. In the same browser, open the link shown on the page and copy the `npsso` value (64 characters).
3. Paste it and click **Connecter PSN**, then pick the child account.
4. Create (or check) the PS4 equipment in **Réglages → Équipements**.

The child must play **signed in to PSN and online**: offline or local profiles cannot be controlled. A change made in the Sony app is overwritten by the agent (the block is re-applied).

### Journal

![Journal](screenshots/10-settings-journal.png)

Everything the agent did: logins, settings, console commands, extra time, box writes. Filter by source (**Équipements** for the TV and phones; TV and Téléphones keep the entries made before 0.21); **réécritures de routine** shows the every-minute box rewrites too.

## How rules combine

For each device, in this order:

1. **Protected** device: always allowed.
2. Device of an **equipment**: allowed if the equipment's extra time is running or its profile is open now. Exceptions: the **PlayStation** is never cut (Sony enforces its limit and the console must stay online); a **Switch** waiting for a Nintendo command stays online until it has received it.
3. Otherwise, the device's own **profile** decides; no profile means **Pas d'internet**.

The platform (Nintendo, Sony) gets the same allowed / blocked state, written only when it changes; a block undone elsewhere is written again (at most every 15 minutes).

Platform writes follow the mode of **Réglages → Box → Application des plannings**: **Arrêtée** writes nothing to Nintendo or Sony, **Simulation** only logs what it would write, **Active** writes. The PlayStation state is read from Sony every 15 minutes (more often only when a timer is about to end or the page is open).

Good to know about the Switch: after each change sent to Nintendo, its Internet stays open until the console has fetched it, for up to 10 minutes if it is off; during that wait no other change is sent, so **Revenir au planning** right after a **+N** reaches the console only once the first change has been received (or after 10 minutes).

## Troubleshooting

| Symptom | What to check |
|---|---|
| Badge not green, **box : … à appliquer** never clears | **Réglages → Box**: mode is **Active**, box reachable. The agent writes nothing if the box's own parental schedule is not "everything off" (see the README). |
| A new device has no Internet | Expected: assign it a profile. |
| Switch shows "envoi en cours" | The console must be online to receive the change; the agent keeps its Internet open while waiting (up to 10 min). |
| Red error under a console | Nintendo or PSN unreachable or session expired: nothing is sent to the console until it is back; the Wi-Fi still follows the profile. Reconnect the account in **Réglages → Switch** or **PS4** if asked. |
| PlayStation shows **PSN à reconnecter** | Paste a new `npsso` in **Réglages → PS4**. |
| Extra time given but an app still offline | Restart the app; some apps reconnect slowly. |
