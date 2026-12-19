# Van OBD

Reads the van's engine through an OBD adapter, puts the readings into Home Assistant, records trips, and adds a
**Van engine** page to the sidebar (live gauges, EGR health, fault codes, trips with replay and CSV download).

## Adapter

- **Bluetooth (`connection: ble`)** – a Bluetooth Low Energy adapter left in the OBD socket, e.g. vLinker MC+.
  It's found automatically by name; to pick a specific one, put its name or address in `adapter`.
  Choose one that sleeps when the van is off, so it doesn't drain the battery.
- **USB (`connection: usb`)** – e.g. vLinker FS on a cable, plugged into the Pi that runs Home Assistant. `serial_port` is usually `/dev/ttyUSB0`; if that isn't there, the add-on finds the adapter itself. It wakes a sleeping adapter, and while the van is parked it only reads the battery voltage from the adapter (nothing is sent to the van) and connects as soon as the engine starts.
- **Demo (`connection: demo`)** – a simulated automatic van for trying things out.

When the van is off the add-on waits and reconnects by itself when the engine starts.

If Bluetooth gets stuck (the adapter is seen but won't connect, or disappears after a failed connection) the
add-on forgets the adapter and restarts the Pi's Bluetooth by itself; the Log tab says "Restarting the Pi's
Bluetooth" when it does. Only connect one thing to the adapter at a time: while a phone or tablet app is connected
to it, the Pi can't see it. If the log keeps saying "not found" with the engine running, unplug the adapter for
10 seconds – its own firmware has hung, which no software can reset.

## Recording trips

- **Record trip** switch (or the ● Record button on the Van engine page) starts and stops a trip.
- **Auto-record every drive** starts a trip whenever the engine is running.
- A trip survives a stop of up to 10 minutes; after that it is saved automatically.
- Trips are saved as CSV files in `/share/van_obd` (reachable with the Samba add-on), and listed on the
  Van engine page to replay or download. **Last trip** in Home Assistant has the summary: distance, time,
  mpg, maximum boost and temperatures, EGR result and any fault codes.

## Sending trips off the Pi automatically

Set `upload` and each finished trip is sent automatically. If the van has no internet when the trip ends, it
waits in a queue (kept across restarts) and goes the next time there's a connection. The add-on's log and the
Van engine page say when each trip has been sent.

### Google Drive (`upload: google_drive`)

Trips land in a **Van trips** folder in your Drive, plus a **Van trip log** spreadsheet with one row per trip
(miles, minutes, mpg, maximum boost and temperatures, EGR result, fault codes, link to the CSV).
It uses a small script that runs in your own Google account, so the add-on never needs your Google password.

1. Go to <https://script.google.com>, signed in to the Google account you want the trips in → **New project**.
2. Delete what's there and paste in the whole of
   [`extras/drive-upload.gs`](https://github.com/AndySchof/van-obd-addon/blob/main/extras/drive-upload.gs).
3. On the `const KEY = …` line, change the text in quotes to a long password of your own. Save.
4. **Deploy → New deployment** → the cog → **Web app**. *Execute as:* **Me**. *Who has access:* **Anyone**. **Deploy**.
5. Google asks you to allow access to your Drive and Sheets: **Authorise access** → your account →
   *Advanced* → *Go to (project name)* → **Allow**. (It's your own script, so Google shows this warning.)
6. Copy the **Web app URL** (it ends in `/exec`).
7. In the add-on's **Configuration**: `upload: google_drive`, `drive_url:` the URL, `drive_key:` the same password
   as step 3. Save and restart the add-on.

"Anyone" only means the address accepts uploads; without the matching password the script refuses them.
If you edit the script later, use **Deploy → Manage deployments → edit → New version** so the URL stays the same.

### Weekly report by email

A weekly Claude check (set up separately) reads the **Van trip log** sheet and saves a **Van report …** file in
your Drive; the script emails it to you and files it in **Van trips → Reports**. To switch the emailing on:

1. Open your script at <https://script.google.com>.
2. Replace everything with the latest `extras/drive-upload.gs` and put your own password back on the `KEY` line. Save.
3. In the bar at the top, pick **setup** in the drop-down next to **Debug**, then click **Run**. Allow the
   new permissions (Google asks again because it can now send email as you).
4. **Deploy → Manage deployments** → pencil icon → *Version:* **New version** → **Deploy** (keeps the same URL).

### GitHub (`upload: github`)

Each trip is committed to a repository as `trips/2026-12/van-trip-….csv`. **Use a private repository** – the
file names include part of the VIN.

1. On GitHub create a new **private** repository, e.g. `van-trips`.
2. **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
   Repository access: *Only select repositories* → `van-trips`. Permissions: **Contents: Read and write**.
3. In the add-on: `upload: github`, `github_repo: yourname/van-trips`, `github_token:` the token.

## Options

| Option | Meaning |
|---|---|
| `connection` | `ble`, `usb` or `demo` |
| `adapter` | Bluetooth name or address (blank = find automatically) |
| `serial_port` | USB adapter's port |
| `engine_litres` | Engine size, used for the EGR gas-flow estimate (2.0 for the Trafic 2.0 dCi) |
| `publish_seconds` | How often readings go to Home Assistant (the trip files are always full speed) |
| `upload` | `none`, `google_drive` or `github` – where finished trips are sent |
| `drive_url`, `drive_key` | Google Drive script's web app URL and its password |
| `github_repo`, `github_token`, `github_folder` | Repository (`owner/name`), access token, and folder (default `trips`) |

Needs the Mosquitto broker add-on.
