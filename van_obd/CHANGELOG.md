## 0.3.8
- USB: a trip is now saved (and sent to Google Drive) 10 minutes after the van is switched off. In 0.3.6–0.3.7 the
  parked wait never ran that check, so the trip stayed open and "Record trip" stayed on.
- USB adapter sleep: after 10 minutes parked the add-on stops talking to the adapter so it can sleep, and listens
  for it waking itself when the engine starts. As a fallback it checks every 10 minutes.
- The dashboard blanks the gauges when the van disconnects, instead of showing the last readings frozen.
- Adapter benchmark: each trip now records the adapter (USB or Bluetooth), readings per second and data dropouts
  (no reading for over 2 s). They appear as new columns in "Van trip log" automatically; paste Drive script v4
  (extras/drive-upload.gs) for tidy column names.

## 0.3.7
- USB: the adapter is now found by its USB name (e.g. "vLinker FS"), not by port number. 0.3.6 used the default
  /dev/ttyUSB0, which on this Pi belongs to another USB device; the vLinker was on ttyUSB1, so nothing connected.
  If the adapter isn't found, the log lists the USB serial devices it can see.
- A device that isn't recognisably an OBD adapter only gets a single gentle check: no DTR toggling, resets or
  USB reset. Serial writes now time out instead of hanging.

## 0.3.6
- USB adapters (vLinker FS): the add-on now wakes a sleeping adapter (bare returns, then DTR, then a warm start)
  instead of giving up. While the van is parked it reads the battery voltage from the adapter every 15 s, which
  sends nothing to the van, and only asks the van itself when something changes (13.0 V+ engine running, a 0.3 V
  jump, or every 5 minutes). Below 12.2 V it checks once a minute. Previously it asked the van every 10 s.
- If the USB port name changes (ttyUSB0 → ttyUSB1) the adapter is found automatically.
- If the adapter is plugged in but won't answer 3 times, its USB connection is reset (at most every 30 minutes).

## 0.3.5
- Bluetooth recovery: if a connection attempt fails part-way, the Pi now forgets the adapter and, if it then
  vanishes or keeps failing (3 tries), switches its own Bluetooth off and on again. Previously a half-finished
  connection could leave the adapter hidden until it was unplugged (13–14 Dec). If it isn't seen for 5 minutes
  the Pi's Bluetooth is also restarted (then at most every 30 minutes while the van is parked).
- An adapter that connects but doesn't answer gets a second reset (ATWS, ATZ) before giving up.
- Trip length now ends at the last reading, not after the 10-minute wait for the van to come back.
- Google Drive script version 3: a trip sent again updates its row in "Van trip log" instead of adding another;
  "removeDuplicateTrips" tidies rows already repeated. Paste the new script to get this.

## 0.3.4
- Trip health figures: "warm" now means 70 °C+ (was 80 °C), so cruising figures fill in on vans whose engine runs
  cooler. New: full-load boost average and peak (for vans that do not report a boost target) and the highest
  coolant temperature while driving.

## 0.3.3
- Bluetooth: if a session fails part-way (for example while first talking to the van), the Pi now makes sure it
  lets go of the adapter, so it can be found again on the next drive instead of staying invisible.
- The log now says what the adapter problem was, instead of a blank message.

## 0.3.2
- Bluetooth: lets go of the adapter properly when the add-on stops or updates, and if a leftover connection is
  hiding the adapter, drops it and searches again (previously the adapter needed unplugging after an update).

## 0.3.1
- Fix: no turbo boost on engines that list the detailed boost reading (PID 70) but leave actual boost empty.
  The add-on now checks what each reading really delivers and falls back to manifold pressure (87, then 0B).

## 0.3.0
- Each trip now records like-for-like health numbers for week-to-week comparison: boost shortfall at full load,
  cruising coolant/oil/intake/DPF readings, warm-up time, battery voltage at start and while running, idling %,
  DPF regens. They appear in Last trip and as columns in the Google Drive trip log.
- Google Drive script version 2: adds those columns and emails the weekly van report.

## 0.2.0
- Finished trips can be sent automatically to Google Drive (CSV + a trip-log spreadsheet) or a private GitHub
  repository. Trips that end without internet are queued and sent later.

## 0.1.0
- First version: Bluetooth LE / USB / demo connection, Home Assistant sensors over MQTT, Record and Auto-record,
  trip CSVs and summaries, fault codes and emissions self-tests, EGR health, Van engine sidebar page.
