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

## Recording trips

- **Record trip** switch (or the ● Record button on the Van engine page) starts and stops a trip.
- **Auto-record every drive** starts a trip whenever the engine is running.
- A trip survives a stop of up to 10 minutes; after that it is saved automatically.
- Trips are saved as CSV files in `/share/van_obd` (reachable with the Samba add-on), and listed on the
  Van engine page to replay or download. **Last trip** in Home Assistant has the summary: distance, time,
  mpg, maximum boost and temperatures, EGR result and any fault codes.

## Options

| Option | Meaning |
|---|---|
| `connection` | `ble`, `usb` or `demo` |
| `adapter` | Bluetooth name or address (blank = find automatically) |
| `serial_port` | USB adapter's port |
| `engine_litres` | Engine size, used for the EGR gas-flow estimate (2.0 for the Trafic 2.0 dCi) |
| `publish_seconds` | How often readings go to Home Assistant (the trip files are always full speed) |

Needs the Mosquitto broker add-on.
