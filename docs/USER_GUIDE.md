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
  - [Family Link](#family-link)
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
7. Optional: connect Google Family Link in **Réglages → Family Link**: pc-home then locks, unlocks and gives bonus time to each phone it drives (see [Family Link](#family-link)).

The badge at the top right sums up the agent state: **Plannings appliqués** (profiles applied), simulation, or stopped.

## Language

The flag at the top right shows the current language (**FR** or **EN**); click it to switch. The page changes at once, without reloading, and the choice is remembered in the browser. On the first visit the language follows the browser: French if it is set to French, English otherwise.

Names you give (device nicknames, schedule names) are never translated. Most messages coming from the agent (journal, errors) are translated too; a rare one may stay in French.

![English version](screenshots/30-en-wifi.png)

## Daily use

### Wi-Fi and Ethernet: the devices

Since 0.23.6 the Wi-Fi view starts with an **Équipements** section: one card per equipment that has a Wi-Fi network device (phone, console), always shown with its controls (schedule, extra time) whether the device is on the box's Wi-Fi or not (another network, mobile data, off). Its other network devices are not listed again below.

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
- a **platform**: **Nintendo Switch**, **PlayStation 4**, **Family Link** (for a child's Android phone), or **aucune** (none) for a TV or a phone. There is at most one Switch and one PS4 equipment;
- a **profile**.

**Nouvel équipement** adds one; **Enregistrer** saves, **Supprimer** deletes it (its devices go back to their own profile; a console is blocked first when the agent can reach it, otherwise it keeps its last state). A network device belongs to one equipment only. Every device of the PlayStation 4 equipment keeps Internet at all times: tick only the console there.

With the **Family Link** platform, also pick the child and the device in **Enfant et appareil Family Link** (lists read from Google, see [Family Link](#family-link)), then tick the phone's network devices: Google does not give the phone's MAC address, so this match is manual. The card then shows the Family Link state wanted by pc-home and the state read at Google; the phone's Wi-Fi follows the profile and extra time as for any equipment.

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

### Family Link

Since 0.23 **pc-home drives Family Link** for each phone equipment, and **its schedule and extra time come before anything set in Family Link** (bedtime, daily limit, school time, locks and bonuses given from the app):

| Equipment | Family Link |
|---|---|
| Extra time running (**+N**) | **bonus** up to the end of the extra time (a new **+N** gives a new bonus, then the old one is cancelled) |
| Schedule open | **bonus** up to the end of the schedule's range (24 h at most, renewed one hour before its end) |
| Blocked (schedule closed, **Revenir au planning**, end of the extra time) | every bonus and unlock cancelled, including those given from the app, then **locked** |

- Each write is confirmed by its own record in the day's list of changes at Google (the « locked » state read on the phone is not enough: a bedtime hides the real state). An unconfirmed write is retried after 5, 15, then 60 minutes; each write is noted in the journal (action, override id, cancellations, confirmation).
- **Family Link first (0.23.6, default)**: a phone's Wi-Fi is **never cut**: Google must reach the phone to change its time, and a phone with mobile data was never cut anyway. Locks and bonuses are written at once and the card reads « box : jamais coupée (Family Link) ». The box cuts the phone by its schedule **only as a backstop**, while Family Link cannot be trusted: not configured, session expired, Google refusing or the reading failing, or a lock still unconfirmed after 15 minutes, or missing again once its 3 rewrites of the day are used up. The card then says « secours box : le Wi-Fi suit le planning (…) » and the journal notes each switch. In backstop the sequence below applies. `FL_WIFI=planning` brings back the previous behaviour (the Wi-Fi always follows the schedule, with the sequence below).
- **Wi-Fi and Family Link in sequence** (`FL_WIFI=planning`, or backstop): a phone only gets a Family Link change while it is online. When it becomes allowed, its Wi-Fi opens first and the bonus follows a minute later; when it becomes blocked, the lock goes first and the Wi-Fi is cut two minutes after the lock is confirmed (also when the lock fails: the Wi-Fi is still cut). The card says « Wi-Fi coupé dans … » or « bonus Family Link dans … » meanwhile. When the lock has to be written again later in a blocked range while the Wi-Fi is cut (lock gone at Google, unlock or bonus given from the app), the Wi-Fi is opened again first, the lock follows a minute later and the Wi-Fi is cut two minutes after its confirmation: a phone without mobile data would otherwise never get it (0.23.6). The same goes for a lock tried again after a refused or unconfirmed write. The card says « Wi-Fi rouvert : verrouillage Family Link reposé dans … » meanwhile. The Wi-Fi is opened again at most 4 times a day per phone (then the lock is written with the Wi-Fi cut). If Google drops the lock at the change of day, the Wi-Fi may open for 1 to 3 minutes just after midnight; an unlock or bonus given again and again from the app opens it each time, within that daily cap. Both steps start at their deadline, and a restart of the agent does not start the wait again.
- Every 15 minutes pc-home checks that list and writes again if something else holds the phone (unlocked or locked from the app, bonus given from the app, change of day).
- Google does not always list pc-home's lock (seen during a bedtime): the lock is then taken as done when nothing contrary (bonus, unlock) is read, the card says so, and a missing lock alone is written again at most 3 times per blocked range and per day. A check is also made right after midnight.
- A bonus given from the Family Link app **with the dedicated parent account** counts as pc-home's own (it may be replaced or cancelled); use your main account in the app.
- Turning off the daily limit, bedtime and school time in the Family Link app is still advised (fewer writes); **Réglages → Family Link** shows, under **pc-home décide**, the ones the last reading still shows.
- **Réglages → Box → Application des plannings**: **Arrêtée** = nothing written to Google, **Simulation** = the journal says what would be written, **Active** = written.
- The card shows **Family Link voulu** (locked, bonus until HH:MM) and **Family Link chez Google** (the state Google holds, with its reason: a phone that is offline may not have received it yet), screen time left and used, and any error. The state at Google is read again right after each write. Changing the schedule of a phone does not write anything to Google when the state already in place still holds (same end of bonus, or still locked).

There is no public Google API: the agent uses the web session of a **dedicated parent Google account** (create one and add it as a second parent in Family Link; never use your main account). The sign-in happens in a separate **login service** (the `familylink-auth` container of the HAFamilyLink project, run as its own stack on the server), which keeps the session; the agent reads it from there.

1. Deploy the login service and note its address (e.g. `http://<server>:8099`) and its API key; set `FAMILYLINK_GOOGLE_API_KEY` in the agent's `.env` (see the README), without it the reading stays disabled.
2. In **Réglages → Family Link**, fill **Adresse du service**, **Clé d'API du service** and, for display, the parent account's email; **Enregistrer**. The key is never shown again.
3. **Se connecter à Google**: the agent asks the login service to open the Google sign-in (the service key stays on the server) and the page opens the service's screen (noVNC, asks the service's VNC password) in a new tab. Sign in there with the dedicated account (no Google password is typed in this page). The settings page follows the sign-in by itself; then **Session Google** turns **connectée** and lists the children and their devices.
4. Create the phone equipment with the **Family Link** platform (see [Equipment](#équipements-equipment)).

The state is read every 5 minutes, and at most every 2 minutes while the page is open. When Google ends the session (HTTP 401, on a reading or a write), the state shows **expirée** and the cards say so: the agent stops calling Google (no reading, no write) until you sign in again with **Se connecter à Google**; the phone keeps its last Family Link state and its Wi-Fi still follows the schedule. If Google refuses a reading or a write without ending the session (HTTP 403 or 429), the agent tries again after 5, 15, then 60 minutes. If the signed-in Google account is not the expected parent email, the page warns.

### Journal

![Journal](screenshots/10-settings-journal.png)

Everything the agent did: logins, settings, console commands, extra time, box writes. Filter by source (**Équipements** for the TV and phones; TV and Téléphones keep the entries made before 0.21); **réécritures de routine** shows the every-minute box rewrites too.

## How rules combine

For each device, in this order:

1. **Protected** device: always allowed.
2. Device of an **equipment**: allowed if the equipment's extra time is running or its profile is open now. Exceptions: the **PlayStation** is never cut (Sony enforces its limit and the console must stay online); a **Switch** waiting for a Nintendo command stays online until it has received it.
3. Otherwise, the device's own **profile** decides; no profile means **Pas d'internet**.

The platform (Nintendo, Sony) gets the same allowed / blocked state, written only when it changes; a block undone elsewhere is written again (at most every 15 minutes).

Platform writes follow the mode of **Réglages → Box → Application des plannings**: **Arrêtée** writes nothing to Nintendo, Sony or Google (Family Link), **Simulation** only logs what it would write, **Active** writes. The PlayStation state is read from Sony every 15 minutes (more often only when a timer is about to end or the page is open).

Good to know about the Switch: after each change sent to Nintendo, its Internet stays open until the console has fetched it, for up to 10 minutes if it is off; during that wait no other change is sent, so **Revenir au planning** right after a **+N** reaches the console only once the first change has been received (or after 10 minutes).

## Troubleshooting

| Symptom | What to check |
|---|---|
| Badge not green, **box : … à appliquer** never clears | **Réglages → Box**: mode is **Active**, box reachable. The agent writes nothing if the box's own parental schedule is not "everything off" (see the README). |
| A new device has no Internet | Expected: assign it a profile. |
| Switch shows "envoi en cours" | The console must be online to receive the change; the agent keeps its Internet open while waiting (up to 10 min). |
| Red error under a console | Nintendo or PSN unreachable or session expired: nothing is sent to the console until it is back; the Wi-Fi still follows the profile. Reconnect the account in **Réglages → Switch** or **PS4** if asked. |
| PlayStation shows **PSN à reconnecter** | Paste a new `npsso` in **Réglages → PS4**. |
| Phone card shows **session Google expirée** | **Réglages → Family Link → Se connecter à Google**, sign in with the dedicated parent account, then **Actualiser**. |
| Phone locks by itself inside its schedule | Look in the journal for the last **écriture Family Link** line of the phone and its **confirmation**. Turning off bedtime, daily limit and school time in the Family Link app avoids it (warning in **Réglages → Family Link**). |
| Phone card shows **bonus posé dans l'appli Family Link** | A bonus was given in the Family Link app: pc-home replaces it with its own state at its next check (15 min at most). |
| Phone card shows **appareil Family Link introuvable** | The device was removed from Family Link or another one was chosen: pick it again in the phone's equipment. |
| Extra time given but an app still offline | Restart the app; some apps reconnect slowly. |
