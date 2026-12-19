"""Talking to an ELM327-type OBD adapter (vLinker and similar) over Bluetooth LE, USB serial, or a simulated van.

Every link has the same shape: open(), send(command, timeout) -> reply text (up to the '>' prompt), close().
The engine logic on top is a port of the browser dashboard's (van-dashboard/index.html), so both behave the same.
"""
import asyncio
import math
import random
import re
import logging
import time

def hex_bytes(s):
    s = re.sub(r'[^0-9A-Fa-f]', '', s)
    return [int(s[i:i + 2], 16) for i in range(0, len(s) - 1, 2)]


log = logging.getLogger('van_obd')


class LinkError(Exception):
    pass


class AdapterStuck(LinkError):
    """The adapter was seen but wouldn't connect, or connected but didn't answer: a state that a plain retry often
    doesn't clear, so the add-on escalates (forget the adapter, then restart the Pi's Bluetooth)."""


# ---------- BlueZ (the Pi's Bluetooth) over D-Bus ----------
async def _bluez(fn):
    from dbus_fast import BusType
    from dbus_fast.aio import MessageBus
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        return await fn(bus)
    finally:
        bus.disconnect()


async def _call(bus, path, iface, member, signature='', body=None):
    from dbus_fast import Message, MessageType
    r = await bus.call(Message(destination='org.bluez', path=path, interface=iface, member=member,
                               signature=signature, body=body or []))
    if r.message_type == MessageType.ERROR:
        raise RuntimeError(f"{r.error_name}: {' '.join(map(str, r.body))}".strip())
    return r


async def _objects(bus):
    r = await _call(bus, '/', 'org.freedesktop.DBus.ObjectManager', 'GetManagedObjects')
    return r.body[0]


async def reset_bluetooth():
    """Switch the Pi's own Bluetooth off and on again. Clears most stuck states on the Pi's side (the adapter in
    the van can still need unplugging if its own firmware has hung). Returns the controllers reset, e.g. ['hci0']."""
    from dbus_fast import Variant

    async def go(bus):
        done = []
        for path, ifaces in (await _objects(bus)).items():
            if 'org.bluez.Adapter1' not in ifaces:
                continue
            for on in (False, True):
                await _call(bus, path, 'org.freedesktop.DBus.Properties', 'Set', 'ssv',
                            ['org.bluez.Adapter1', 'Powered', Variant('b', on)])
                await asyncio.sleep(3)
            done.append(path.rsplit('/', 1)[-1])
        return done
    return await _bluez(go)


# ---------- Bluetooth LE (vLinker MC+, OBDLink CX and other BLE adapters) ----------
class BleLink:
    """Finds the adapter by name or address, then uses its serial-style service: one characteristic we write
    commands to and one that notifies replies. Different adapters use different IDs, so we look for the pair."""
    NAMES = re.compile(r'vlinker|obd|elm|ios-vlink|android-vlink|veepeak|obdlink|kiwi|v-link|icar', re.I)

    def __init__(self, adapter=''):
        self.want = (adapter or '').strip()
        self.client = None
        self.buf = ''
        self.event = asyncio.Event()

    async def open(self):
        from bleak import BleakClient
        dev = await self._find()
        if not dev and await self._release_stale():   # a connection left over from before a restart hides it
            dev = await self._find()
        if not dev:
            raise LinkError('Bluetooth adapter not found (van off, or out of range?)')
        self.name = f'{dev.name} ({dev.address})'
        self.client = BleakClient(dev, timeout=20)
        try:
            await self.client.connect()
            await self._setup()
        except LinkError:
            raise
        except Exception as e:
            await self.close()
            await self._forget()   # clears what BlueZ remembers about it (a stale cache can block every reconnect)
            raise AdapterStuck(f'Adapter seen but would not connect ({e or type(e).__name__})')

    async def _setup(self):
        notify = write = None
        for svc in self.client.services:
            n = [c for c in svc.characteristics if {'notify', 'indicate'} & set(c.properties)]
            w = [c for c in svc.characteristics if {'write', 'write-without-response'} & set(c.properties)]
            if n and w and not svc.uuid.startswith('0000180'):   # skip the standard info services
                notify, write = n[0], w[0]
                break
        if not notify:
            await self.client.disconnect()
            raise AdapterStuck('Connected, but the adapter has no serial service I recognise')
        self.write_char = write
        self.with_response = 'write' in write.properties and 'write-without-response' not in write.properties
        await self.client.start_notify(notify, self._on_data)

    def _wanted(self, name, address):
        if re.fullmatch(r'([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}', self.want):
            return (address or '').upper() == self.want.upper()
        if not name:
            return False
        return self.want.lower() in name.lower() if self.want else bool(self.NAMES.search(name))

    async def _find(self):
        from bleak import BleakScanner
        return await BleakScanner.find_device_by_filter(lambda d, ad: self._wanted(d.name, d.address), timeout=15)

    async def _release_stale(self):
        """If the Pi's Bluetooth still holds a connection to the adapter (the add-on was restarted or updated while
        connected), the adapter stops advertising and can't be found. Ask BlueZ to drop that connection."""
        try:
            from dbus_fast import BusType, Message
            from dbus_fast.aio import MessageBus
            bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
            try:
                reply = await bus.call(Message(destination='org.bluez', path='/', interface='org.freedesktop.DBus.ObjectManager',
                                               member='GetManagedObjects'))
                dropped = False
                for path, ifaces in reply.body[0].items():
                    d = ifaces.get('org.bluez.Device1')
                    if not d or not d.get('Connected') or not d['Connected'].value:
                        continue
                    name = d['Name'].value if 'Name' in d else (d['Alias'].value if 'Alias' in d else '')
                    if self._wanted(name, d['Address'].value if 'Address' in d else ''):
                        await bus.call(Message(destination='org.bluez', path=path, interface='org.bluez.Device1', member='Disconnect'))
                        log.info('Released a leftover Bluetooth connection to %s', name)
                        dropped = True
                if dropped:
                    await asyncio.sleep(3)   # give the adapter a moment to start advertising again
                return dropped
            finally:
                bus.disconnect()
        except Exception as e:
            log.info('Could not check for a leftover Bluetooth connection: %s', e)
            return False

    async def _forget(self):
        """Remove the adapter from BlueZ's device list; the next scan finds it afresh."""
        async def go(bus):
            for path, ifaces in (await _objects(bus)).items():
                d = ifaces.get('org.bluez.Device1')
                if not d:
                    continue
                name = d['Name'].value if 'Name' in d else (d['Alias'].value if 'Alias' in d else '')
                if self._wanted(name, d['Address'].value if 'Address' in d else ''):
                    await _call(bus, d['Adapter'].value, 'org.bluez.Adapter1', 'RemoveDevice', 'o', [path])
                    log.info('Forgot the Bluetooth adapter %s so it is found afresh', name)
        try:
            await asyncio.wait_for(_bluez(go), 15)
        except Exception as e:
            log.info('Could not forget the Bluetooth adapter: %s', e)

    def _on_data(self, _, data):
        self.buf += data.decode('latin-1')
        if '>' in self.buf:
            self.event.set()

    async def send(self, cmd, timeout=3.0):
        if not self.client or not self.client.is_connected:
            raise LinkError('Bluetooth connection lost')
        self.buf = ''
        self.event.clear()
        data = (cmd + '\r').encode()
        for i in range(0, len(data), 20):   # small chunks suit every BLE adapter
            await self.client.write_gatt_char(self.write_char, data[i:i + 20], response=self.with_response)
        try:
            await asyncio.wait_for(self.event.wait(), timeout)
        except asyncio.TimeoutError:
            return 'TIMEOUT'
        out = self.buf[:self.buf.index('>')]
        self.buf = ''
        return out

    async def close(self):
        try:
            if self.client:
                await asyncio.wait_for(self.client.disconnect(), 10)
        except Exception:
            pass
        if self.client:   # after a failed session, make sure BlueZ really let go, or the adapter stays invisible
            try:
                await asyncio.wait_for(self._release_stale(), 15)
            except Exception:
                pass
        self.client = None


# ---------- USB (vLinker FS and other USB adapters) ----------
OBD_HINTS = ('vlinker', 'vgate', 'obdlink', 'obd', 'elm327', 'elm')


def usb_info(port):
    """Manufacturer and product of the USB device behind a serial port, read from /sys
    (e.g. 'www.vgatemall.com vLinker FS'). Empty if it can't be found."""
    import os
    try:
        tty = os.path.basename(os.path.realpath(port))
        d = os.path.realpath(f'/sys/class/tty/{tty}/device')
        while d != '/' and not os.path.exists(os.path.join(d, 'idVendor')):
            d = os.path.dirname(d)
        out = []
        for f in ('manufacturer', 'product'):
            try:
                out.append(open(os.path.join(d, f)).read().strip())
            except Exception:
                pass
        return ' '.join(out)
    except Exception:
        return ''


def is_obd(info):
    return any(h in info.lower() for h in OBD_HINTS)


def serial_ports():
    import glob
    return sorted(glob.glob('/dev/ttyUSB*')) + sorted(glob.glob('/dev/ttyACM*'))


def find_serial(wanted=''):
    """Which port to use. A port chosen in the settings is used as given, except the default /dev/ttyUSB0, which is
    only a fallback: other USB serial devices (battery monitors, solar controllers) often take ttyUSB0, and the
    adapter's number can change after the van has slept. So look for the adapter by its USB name first."""
    import glob
    import os
    if wanted and wanted not in ('auto', '/dev/ttyUSB0') and os.path.exists(wanted):
        return wanted
    for p in sorted(glob.glob('/dev/serial/by-id/*')):
        if is_obd(os.path.basename(p)):
            return p
    for p in serial_ports():
        if is_obd(usb_info(p)):
            return p
    if wanted and os.path.exists(wanted):
        return wanted
    return None


def usb_reset(port):
    """Reset the USB device behind a serial port (like unplugging it and plugging it back in). Returns its name."""
    import fcntl
    import os
    tty = os.path.basename(os.path.realpath(port))
    d = os.path.realpath(f'/sys/class/tty/{tty}/device')
    while d != '/' and not os.path.exists(os.path.join(d, 'devnum')):
        d = os.path.dirname(d)
    if d == '/':
        raise RuntimeError(f'no USB device found behind {port}')
    rd = lambda f: open(os.path.join(d, f)).read().strip()
    bus, dev = int(rd('busnum')), int(rd('devnum'))
    with open(f'/dev/bus/usb/{bus:03d}/{dev:03d}', 'wb') as f:
        fcntl.ioctl(f, 0x5514)   # USBDEVFS_RESET
    try:
        return rd('product')
    except Exception:
        return f'USB device {bus}-{dev}'


class SerialLink:
    def __init__(self, port='/dev/ttyUSB0'):
        self.wanted = port or ''
        self.port = None
        self.info = ''
        self.trusted = False
        self.ser = None
        self.late = False

    async def open(self):
        import serial
        self.port = find_serial(self.wanted)
        if not self.port:
            seen = ', '.join(f'{p} ({usb_info(p) or "unknown"})' for p in serial_ports()) or 'none'
            raise LinkError(f'USB OBD adapter not found. USB serial devices on the Pi: {seen}')
        self.info = usb_info(self.port)
        self.trusted = is_obd(self.info) or self.port == self.wanted != '/dev/ttyUSB0'
        try:
            self.ser = serial.Serial(self.port, 115200, timeout=0.05, write_timeout=2)
        except Exception as e:
            raise LinkError(f'USB adapter not found on {self.port}: {e}')
        self.name = f'{self.port} ({self.info})' if self.info else self.port

    def _exchange(self, cmd, timeout):
        if self.late:   # a reply that arrived after a timeout would be mistaken for the next answer
            time.sleep(0.25)
            self.late = False
        self.ser.reset_input_buffer()
        self.ser.write((cmd + '\r').encode())
        buf, end = '', time.monotonic() + timeout
        while time.monotonic() < end:
            chunk = self.ser.read(256)
            if chunk:
                buf += chunk.decode('latin-1')
                if '>' in buf:
                    return buf[:buf.index('>')]
        self.late = True
        return 'TIMEOUT'

    def _nudge(self, toggle_dtr):
        """Wake a sleeping adapter: (optionally) drop and raise DTR, then send bare returns until it gives a '>'."""
        if toggle_dtr:
            self.ser.dtr = False
            time.sleep(0.2)
            self.ser.dtr = True
            time.sleep(0.5)
        for _ in range(6):
            self.ser.reset_input_buffer()
            self.ser.write(b'\r')
            buf, end = '', time.monotonic() + 0.6
            while time.monotonic() < end:
                chunk = self.ser.read(64)
                if chunk:
                    buf += chunk.decode('latin-1')
                    if '>' in buf:
                        time.sleep(0.1)
                        self.ser.reset_input_buffer()
                        self.late = False
                        return True
            time.sleep(0.3)
        return False

    async def send(self, cmd, timeout=3.0):
        try:
            return await asyncio.get_running_loop().run_in_executor(None, self._exchange, cmd, timeout)
        except Exception as e:
            raise LinkError(f'USB adapter: {e}')

    async def wake(self):
        """Get a '>' prompt out of the adapter however asleep it is: returns, then DTR, then a warm start."""
        run = lambda *a: asyncio.get_running_loop().run_in_executor(None, *a)
        try:
            if not self.trusted:   # not obviously an OBD adapter: only a gentle check, never DTR / resets
                if await run(self._nudge, False):
                    r = (await self.send('ATI', 2)).upper()
                    if any(h in r for h in ('ELM', 'VLINKER', 'STN', 'OBD')):
                        self.trusted = True
                        return
                raise LinkError(f'{self.name} is not an OBD adapter (it may be another USB device) – '
                                f'set serial_port in the add-on Configuration to the adapter\'s port')
            if await run(self._nudge, False) or await run(self._nudge, True):
                return
            if (await self.send('ATWS', 3)) != 'TIMEOUT' or (await self.send('ATZ', 6)) != 'TIMEOUT':
                return
        except LinkError:
            raise
        except Exception as e:
            raise LinkError(f'USB adapter: {e}')
        raise AdapterStuck('USB adapter is plugged in but not answering')

    async def voltage(self):
        """Battery voltage measured by the adapter itself (ATRV). Sends nothing to the van, so it can't wake it."""
        m = re.search(r'(\d{1,2}\.\d)\s*V', await self.send('ATRV', 2))
        return float(m.group(1)) if m else None

    def _listen(self, secs):
        """Send nothing; return whatever the adapter says by itself within secs (it prints its name when it wakes)."""
        buf, end = b'', time.monotonic() + secs
        while time.monotonic() < end:
            buf += self.ser.read(256)
            if buf and not self.ser.in_waiting:
                time.sleep(0.2)
                if not self.ser.in_waiting:
                    break
        return buf.decode('latin-1')

    async def wait_for_van(self, say, tick=None, parked_secs=15, low_secs=60, low_volts=12.2, try_every=300,
                           sleep_after=600, sleep_check=600):
        """While the van is parked, wait for the engine without draining the battery.

        For the first 10 minutes it reads the battery voltage from the adapter every 15 s (no traffic to the van) and
        only asks the van itself (0100) when something changes: 13.0 V+ (engine running), a 0.3 V jump, or every
        5 minutes. Below 12.2 V it checks once a minute.
        After 10 minutes it stops talking altogether so the adapter can go to sleep, and just listens: when the engine
        starts, the adapter wakes itself and prints its name, which ends the wait. As a fallback it also checks every
        10 minutes (in case this adapter doesn't wake itself). tick() is awaited every few seconds (it closes a finished trip).
        Returns as soon as the van answers."""
        await self.wake()
        for c in ('ATE0', 'ATS0', 'ATSP0'):
            await self.send(c, 2)
        prev, last_ask, told, misses = None, None, False, 0
        since = time.monotonic()
        run = lambda *a: asyncio.get_running_loop().run_in_executor(None, *a)
        while True:
            if time.monotonic() - since >= sleep_after:
                say('Van still parked: letting the USB adapter sleep. It wakes when the engine starts.')
                last = time.monotonic()
                woke = ''
                while not woke and time.monotonic() - last < sleep_check:
                    try:
                        woke = (await run(self._listen, 10)).strip()
                    except Exception as e:
                        raise LinkError(f'USB adapter: {e}')
                    if tick:
                        await tick()
                if woke:
                    say(f'USB adapter woke by itself ({" ".join(woke.split())[:40]}) – checking the van.')
                await self.wake()
                for c in ('ATE0', 'ATS0'):
                    await self.send(c, 2)
                since, prev, last_ask, told = time.monotonic(), None, None, bool(not woke)
            v = await self.voltage()
            if v is None:
                misses += 1
                if misses >= 2:   # dozed off between checks: nudge it again (raises AdapterStuck if it won't wake)
                    await self.wake()
                    misses = 0
            else:
                misses = 0
            now = time.monotonic()
            running = v is not None and v >= 13.0
            changed = v is not None and prev is not None and abs(v - prev) >= 0.3
            low = v is not None and v < low_volts
            if running or changed or (not low and (last_ask is None or now - last_ask >= try_every)):
                last_ask = now
                r = re.sub(r'\s', '', await self.send('0100', 10)).upper()
                if '4100' in r:
                    say(f'Van is awake (battery {v} V) – connecting.' if v else 'Van is awake – connecting.')
                    return v
            if not told and v is not None:
                say(f'Van parked (battery {v} V). Checking every {parked_secs} s for 10 minutes, then the USB adapter '
                    f'is left to sleep until the engine starts.')
                told = True
            if low and prev is not None and prev >= low_volts:
                say(f'Battery is low ({v} V): checking only once a minute until the engine starts.')
            if v is not None:
                prev = v
            end = time.monotonic() + (low_secs if low else parked_secs)
            while time.monotonic() < end:
                if tick:
                    await tick()
                await asyncio.sleep(min(5, max(0, end - time.monotonic())))

    async def close(self):
        try:
            self.ser and self.ser.close()
        except Exception:
            pass
        self.ser = None


# ---------- A simulated automatic van for testing (answers like a real adapter) ----------
class SimLink:
    name = 'demo van'

    async def open(self):
        self.t0 = time.monotonic()
        self.hdr = False
        self.only = None
        self.act = 101.0
        self.egr = 0.0

    def state(self):
        t = time.monotonic() - self.t0
        cyc = t % 40
        pull = 22 < cyc < 30
        rpm = 1600 + (cyc - 22) * 330 if pull else 1700 + 250 * math.sin(t / 3) + (-900 + cyc * 225 if cyc < 4 else 0)
        load = 92 if pull else 35 + 15 * math.sin(t / 2.3)
        target = 101 + (175 if pull else 40 + load * 0.6)
        self.act += (target - self.act) * 0.25
        egr_cmd = 30 if load < 50 else 0
        self.egr += (egr_cmd - self.egr) * 0.3
        iat = 32
        air = rpm / 120 * 0.002 * self.act * 1000 / (287 * (iat + 273)) * 1000
        maf = air * 0.92 * (1 - self.egr * 0.009)
        speed = min(110, 35 + t * 0.4 + ((cyc - 22) * 4 if pull else 0))
        gear = 2 if speed < 20 else 3 if speed < 40 else 4 if speed < 60 else 5 if speed < 80 else 6
        return dict(t=t, rpm=rpm, load=load, target=target, act=self.act, speed=speed, egrCmd=egr_cmd, egrAct=self.egr, maf=maf, iat=iat, gear=gear)

    def _fmt(self, ecu, b):
        b = ['%02X' % x for x in b]
        if not self.hdr:
            return ' '.join(b)
        if len(b) <= 7:
            return f'{ecu} 0{len(b)} ' + ' '.join(b)
        out = [f'{ecu} 10 %02X ' % len(b) + ' '.join(b[:6])]
        n = 1
        for i in range(6, len(b), 7):
            out.append(f'{ecu} 2{n % 16:X} ' + ' '.join(b[i:i + 7]))
            n += 1
        return '\r'.join(out)

    async def send(self, cmd, timeout=3.0):
        await asyncio.sleep(0.018)
        if cmd.startswith('AT'):
            if cmd in ('ATH1', 'ATH0'):
                self.hdr = cmd == 'ATH1'
            if cmd.startswith('ATSH'):
                self.only = cmd[4:]
            if cmd == 'ATZ':
                self.hdr, self.only = False, None
            return {'ATRV': '14.2V', 'ATDPN': 'A6', 'ATZ': 'ELM327 v1.5 (demo)'}.get(cmd, 'OK')
        replies = []
        if not self.only or self.only == '7E0':
            m = self._engine(cmd)
            if m:
                replies.append(('7E8', hex_bytes(m)))
        if not self.only or self.only == '7E1':
            g = self._gearbox(cmd)
            if g:
                if replies and random.random() < 0.15:
                    replies.insert(0, ('7E9', g))
                else:
                    replies.append(('7E9', g))
        if not replies:
            return 'NO DATA'
        if len(cmd) == 5:
            replies = replies[:1]
        return '\r'.join(self._fmt(e, b) for e, b in replies)

    def _gearbox(self, cmd):
        if not cmd.startswith('01'):
            return None
        pid = cmd[2:4]
        if pid == '00':
            return [0x41, 0x00, 0x00, 0x30, 0x00, 0x01]
        if pid in ('20', '40', '60', '80'):
            return [0x41, int(pid, 16), 0, 0, 0, 1]
        if pid == 'A0':
            return [0x41, 0xA0, 0x10, 0, 0, 0]
        if pid == 'A4':
            return [0x41, 0xA4, 0x02, self.state()['gear'] << 4, 0, 0]
        if pid == '0C':
            return [0x41, 0x0C, 0, 0]
        if pid == '0B':
            return [0x41, 0x0B, 10]
        return None

    def _engine(self, cmd):
        from obd import PIDS
        if cmd == '03':
            return '43 02 04 01 24 63'
        if cmd == '07':
            return '47 01 04 02'
        if cmd == '0A':
            return '4A 00'
        if cmd == '04':
            return '44'
        if cmd == '0902':
            return '49 02 01 ' + ' '.join('%02X' % ord(c) for c in 'VF1FL000069123456')
        pid = cmd[2:4]
        s = self.state()
        h = lambda n: '%02X' % max(0, min(255, round(n)))
        w = lambda n: h(int(n) // 256) + ' ' + h(int(n) % 256)
        if pid in ('00', '20', '40', '60', '80', 'A0'):
            base, bits = int(pid, 16), [0, 0, 0, 0]
            for k in list(PIDS) + ['01']:
                if k in ('A4', '66'):
                    continue
                n = int(k, 16) - base - 1
                if 0 <= n < 32:
                    bits[n >> 3] |= 0x80 >> (n & 7)
            if base < 0xA0:
                bits[3] |= 1
            return f'41 {pid} ' + ' '.join(h(b) for b in bits)
        odo = 48213.4 + s['t'] * s['speed'] / 3600
        r = {
            '01': '00 0F EB 40',
            '0C': w(round(s['rpm'] * 4)), '0D': h(s['speed']), '04': h(s['load'] * 2.55), '0B': h(min(255, s['act'])), '33': h(101),
            '05': h(128), '0F': h(s['iat'] + 40), '5C': h(135), '46': h(49), '10': w(round(s['maf'] * 100)),
            '23': w(round((350 + s['load'] * 11) * 10)), '2C': h(s['egrCmd'] * 2.55),
            '2D': h(128 + (s['egrAct'] - s['egrCmd']) / max(s['egrCmd'], 1) * 128), '42': w(14150),
            '2F': h(60 * 2.55), '70': '03 ' + w(round(s['target'] * 32)) + ' ' + w(round(s['act'] * 32)) + ' 00 00 00 00',
            '87': '01 ' + w(round(s['act'] * 32)) + ' 00 00', '7A': '01 ' + w(round((6 + s['load'] * 0.12) * 100)) + ' 00 00 00 00',
            '7C': '03 ' + w(round((280 + s['load'] * 3 + 40) * 10)) + ' ' + w(round((250 + s['load'] * 2.5 + 40) * 10)),
            '69': '03 ' + h(s['egrCmd'] * 2.55) + ' ' + h(s['egrAct'] * 2.55) + ' 00 00 00 00',
            '6B': '01 ' + h(140 + s['egrAct'] * 3 + 40) + ' 00 00 00',
            '6A': '03 ' + h((70 if s['load'] < 50 else 100) * 2.55) + ' ' + h((68 if s['load'] < 50 else 99) * 2.55) + ' 00 00',
            '61': h(s['load'] * 0.95 + 125), '62': h(s['load'] * 0.9 + 125), '63': w(340),
            '5E': w(round((1 + s['load'] * 0.18) * 20)),
            'A6': ' '.join(h(int(odo * 10) >> sh & 255) for sh in (24, 16, 8, 0)),
            '85': '20 00 00 00 00 ' + h(46 * 2.55) + ' 00 00 00 00',
            '8B': '11 00 ' + h(38 * 2.55) + ' 00 00 00 00',
        }.get(pid)
        return f'41 {pid} {r}' if r else None

    async def close(self):
        pass
