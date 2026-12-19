"""Van OBD add-on: keeps a connection to the OBD adapter, publishes readings to Home Assistant,
records trips when asked (or every drive), and serves the engine dashboard in the sidebar."""
import asyncio
import json
import logging
import os
import time
import urllib.request
from collections import deque

from aiohttp import web

from elm import BleLink, SerialLink, SimLink, LinkError, AdapterStuck, reset_bluetooth, usb_reset
from obd import Engine
from ha import HA, ha_values
from trips import Trips
from uploader import Uploader

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s', datefmt='%H:%M:%S')
log = logging.getLogger('van_obd')

DATA = os.environ.get('VAN_DATA', '/data')
SHARE = os.environ.get('VAN_TRIPS', '/share/van_obd')
WWW = os.environ.get('VAN_WWW', '/www')
GAP_CLOSE = 600   # a recording survives a stop of up to 10 minutes (fuel, shop); after that the trip is saved
STUCK_RESET = 3   # Bluetooth: after this many tries where the adapter is seen but won't work, restart the Pi's Bluetooth
UNSEEN_RESET = 300   # ...or after this long without seeing it at all (the first reset, then at most every 30 minutes)


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def mqtt_settings():
    """From the Supervisor (the Mosquitto add-on), or environment variables when testing outside Home Assistant."""
    tok = os.environ.get('SUPERVISOR_TOKEN')
    if tok:
        try:
            req = urllib.request.Request('http://supervisor/services/mqtt', headers={'Authorization': f'Bearer {tok}'})
            return json.load(urllib.request.urlopen(req, timeout=10))['data']
        except Exception as e:
            log.warning('Could not get MQTT details from Home Assistant: %s', e)
    return {'host': os.environ.get('MQTT_HOST', 'localhost'), 'port': int(os.environ.get('MQTT_PORT', 1883)),
            'username': os.environ.get('MQTT_USER'), 'password': os.environ.get('MQTT_PASSWORD')}


class App:
    def __init__(self):
        self.opts = {'connection': 'ble', 'adapter': '', 'serial_port': '/dev/ttyUSB0', 'engine_litres': 2.0, 'publish_seconds': 2,
                     'upload': 'none'}
        self.opts.update(load(os.path.join(DATA, 'options.json'), {}))
        if os.environ.get('VAN_CONNECTION'):
            self.opts['connection'] = os.environ['VAN_CONNECTION']
        self.settings = load(os.path.join(DATA, 'settings.json'), {'auto_record': False})
        self.trips = Trips(SHARE)
        self.logs = deque(maxlen=200)
        self.clients = set()
        self.engine = None
        self.link = None
        self.connected = False
        self.want_record = False
        self.codes_wanted = False
        self.last_seen = 0
        self.loop = None
        self.uploader = Uploader(self.opts, SHARE, DATA, self.say)
        self.ha = HA(mqtt_settings(), self._ts(self.set_record), self._ts(self.set_auto), self._ts(self.ask_codes))
        self.ha.pub('auto_record/state', 'ON' if self.settings['auto_record'] else 'OFF')
        self.ha.pub('record/state', 'OFF')
        self.ha.pub('connected', 'OFF')
        self.ha.pub('trip', self.trips.live())
        if self.trips.list():
            self.ha.pub('last_trip', self.trips.list()[0])

    def _ts(self, fn):
        """MQTT callbacks arrive on another thread; hand them to the event loop."""
        return lambda *a: self.loop and self.loop.call_soon_threadsafe(fn, *a)

    def say(self, text):
        log.info(text)
        line = time.strftime('%H:%M:%S  ') + text
        self.logs.append(line)
        self.broadcast({'type': 'log', 'text': line})

    def save_settings(self):
        os.makedirs(DATA, exist_ok=True)
        with open(os.path.join(DATA, 'settings.json'), 'w') as f:
            json.dump(self.settings, f)

    # ----- controls (from Home Assistant or the sidebar page) -----
    def set_record(self, on):
        self.want_record = on
        if on and not self.trips.cur:
            name = self.trips.start(self.engine.vin if self.engine else '')
            self.say(f'Recording started: {name}')
        elif not on and self.trips.cur:
            self.loop.create_task(self.finish_trip())
        self.publish_status()

    def set_auto(self, on):
        self.settings['auto_record'] = on
        self.save_settings()
        self.ha.pub('auto_record/state', 'ON' if on else 'OFF')
        self.say('Auto-record every drive: ' + ('on' if on else 'off'))
        self.publish_status()

    def ask_codes(self):
        self.codes_wanted = True

    async def finish_trip(self):
        if not self.trips.cur:
            return
        extra = self.engine.egr.summary() if self.engine else {}
        extra['adapter'] = {'usb': 'USB', 'ble': 'Bluetooth', 'demo': 'Demo'}.get(self.opts['connection'], self.opts['connection'])
        if self.engine and self.connected:
            try:
                codes = await self.engine.read_codes()
                extra.update({'codes_stored': codes['stored'], 'codes_pending': codes['pending']})
            except Exception:
                pass
        summary = self.trips.stop(extra)
        self.want_record = False
        if summary:
            self.say(f"Trip saved: {summary['headline']}")
            self.ha.pub('last_trip', summary)
            self.uploader.add(summary)
            self.broadcast({'type': 'trips', 'list': self.trips.list()[:50]})
        else:
            self.say('Recording stopped (too short to keep).')
        self.publish_status()

    def publish_status(self):
        self.ha.pub('record/state', 'ON' if self.trips.cur else 'OFF')
        self.ha.pub('trip', self.trips.live())
        self.broadcast(self.status())

    def status(self):
        e = self.engine
        return {'type': 'status', 'connected': self.connected, 'recording': bool(self.trips.cur), 'trip': self.trips.live(),
                'auto': self.settings['auto_record'], 'vin': e.vin if e else '', 'ready': e.ready if e else None,
                'connection': self.opts['connection'], 'litres': self.opts['engine_litres'],
                'upload': self.uploader.mode, 'upload_waiting': len(self.uploader.queue)}

    def broadcast(self, msg):
        if not self.clients:
            return
        data = json.dumps(msg)
        for ws in list(self.clients):
            if not ws.closed:
                self.loop.create_task(ws.send_str(data))

    async def run_uploads(self):
        where = {'google_drive': 'Google Drive', 'github': 'GitHub'}.get(self.uploader.mode)
        if where:
            self.say(f'Finished trips are sent to {where}' + (f' ({len(self.uploader.queue)} waiting).' if self.uploader.queue else '.'))
        while self.uploader.on:
            try:
                sent = await self.loop.run_in_executor(None, self.uploader.step)
            except Exception as e:
                self.say(f'Trip upload problem: {e}')
                sent = []
            for item in sent:
                self.say(f"Trip sent to {where}: {item['file']}")
                self.trips.mark(item['file'], uploaded=item['uploaded'])
                latest = self.trips.list()[:1]
                if latest and latest[0]['file'] == item['file']:
                    self.ha.pub('last_trip', latest[0])
            if sent:
                self.broadcast({'type': 'trips', 'list': self.trips.list()[:50]})
                self.broadcast(self.status())
            await asyncio.sleep(20)

    # ----- the adapter loop: connect, poll, retry forever -----
    def make_link(self):
        c = self.opts['connection']
        if c == 'demo':
            return SimLink()
        if c == 'usb':
            return SerialLink(self.opts.get('serial_port'))
        return BleLink(self.opts.get('adapter'))

    async def run_adapter(self):
        quiet, stuck, unseen_since, last_reset, usb_told = 0, 0, None, 0, False
        while True:
            link = self.link = self.make_link()
            seen = False
            try:
                await link.open()
                seen = True
                unseen_since = None
                if isinstance(link, SerialLink):
                    if not usb_told:
                        self.say(f'USB adapter found on {link.name}. Waking it…')
                        usb_told = True
                    await link.wait_for_van(self.say, self.parked_tick)   # wakes the adapter, then waits cheaply while parked
                    stuck = 0
                else:
                    self.say(f'Adapter found: {getattr(link, "name", "")}')
                self.engine = Engine(link, self.say, float(self.opts['engine_litres']))
                await self.engine.connect()
                self.set_connected(True)
                quiet = stuck = 0
                await self.poll()
            except AdapterStuck as e:
                seen = True
                stuck += 1
                if stuck <= STUCK_RESET or stuck % 30 == 0:
                    self.say(f'{e} (try {stuck}).')
            except LinkError as e:
                if not seen:
                    usb_told = False
                if not seen and unseen_since is None:
                    unseen_since = time.monotonic()
                if quiet % 30 == 0:   # don't fill the log while the van is parked
                    self.say(str(e))
                quiet += 1
            except Exception as e:
                log.exception('Adapter problem')   # full detail in the add-on's Log tab
                self.say(f'Adapter problem: {e or type(e).__name__} – reconnecting.')
                if seen:
                    stuck += 1
            finally:
                self.set_connected(False)
                await link.close()
            if self.trips.cur and time.monotonic() - self.last_seen > GAP_CLOSE:
                await self.finish_trip()
            if isinstance(link, BleLink):
                now = time.monotonic()
                why = None
                if stuck >= STUCK_RESET:
                    why = f'the adapter was seen {stuck} times but would not work'
                elif stuck and not seen:   # a half-finished connection can leave it hidden until reset (13 Dec)
                    why = 'the adapter disappeared after a failed connection'
                elif unseen_since and now - unseen_since > UNSEEN_RESET and now - last_reset > (1800 if last_reset else 0):
                    why = f'the adapter has not been seen for {round((now - unseen_since) / 60)} minutes'
                if why:
                    stuck, last_reset = 0, now
                    await self.reset_bt(why)
            if isinstance(link, SerialLink) and stuck >= STUCK_RESET and link.port and getattr(link, 'trusted', False):
                now = time.monotonic()
                if now - last_reset > (1800 if last_reset else 0):
                    last_reset = now
                    await self.reset_usb(link.port)
            await asyncio.sleep(10)

    async def parked_tick(self):
        """Called while the USB adapter waits for the van: save the trip once the van has been off for 10 minutes."""
        if self.trips.cur and time.monotonic() - self.last_seen > GAP_CLOSE:
            await self.finish_trip()

    async def reset_usb(self, port):
        self.say(f'The USB adapter is plugged in but not answering, so resetting its USB connection ({port}).')
        try:
            name = await self.loop.run_in_executor(None, usb_reset, port)
            self.say(f'USB reset done ({name}). Trying the adapter again.')
        except Exception as e:
            self.say(f'Could not reset the USB adapter: {e or type(e).__name__}. If this keeps happening, unplug it and plug it back in.')
        await asyncio.sleep(5)

    async def reset_bt(self, why):
        self.say(f'Restarting the Pi’s Bluetooth ({why}).')
        try:
            done = await asyncio.wait_for(reset_bluetooth(), 30)
            self.say(f"Bluetooth restarted ({', '.join(done) or 'no controller found'}). Looking for the adapter again.")
        except Exception as e:
            self.say(f'Could not restart the Pi’s Bluetooth: {e or type(e).__name__}')

    def set_connected(self, on):
        if on == self.connected:
            return
        self.connected = on
        self.ha.pub('connected', 'ON' if on else 'OFF')
        if not on:
            self.broadcast({'type': 'state', 's': {}})   # blank the dashboard, don't leave the last readings frozen
            self.say('Van disconnected' + (' – recording paused; it continues if the van is back within 10 minutes.' if self.trips.cur else '.'))
        self.publish_status()

    async def poll(self):
        e, last_pub, last_push, misses = self.engine, 0, 0, 0
        while True:
            got = await e.cycle()
            now = time.monotonic()
            misses = 0 if got else misses + 1
            if misses >= 10:
                raise LinkError('The van stopped answering (ignition off?)')
            self.last_seen = now
            s = e.state
            running = (s.get('rpm') or 0) > 400
            if self.settings['auto_record'] and running and not self.trips.cur:
                self.set_record(True)
            if self.trips.cur:
                self.trips.add(s, now)
            if now - last_push > 0.2:
                last_push = now
                self.broadcast({'type': 'state', 's': {k: v for k, v in s.items() if v is not None}})
            if now - last_pub >= self.opts['publish_seconds']:
                last_pub = now
                vals = ha_values(s)
                self.ha.pub('live', vals, retain=False)
                self.ha.pub('keep', {k: v for k, v in vals.items() if k in ('fuel', 'adblue', 'regenPct', 'odo_mi')})
                if self.trips.cur:
                    self.ha.pub('trip', self.trips.live())
            if self.codes_wanted:
                self.codes_wanted = False
                codes = await e.read_codes()
                self.say(f"Fault codes – stored: {', '.join(codes['stored']) or 'none'}; pending: {', '.join(codes['pending']) or 'none'}; permanent: {', '.join(codes['permanent']) or 'none'}.")
                self.ha.pub('codes', {'count': len(codes['stored']), **codes})
                self.broadcast({'type': 'codes', **codes})

    # ----- the sidebar page -----
    async def index(self, req):
        return web.FileResponse(os.path.join(WWW, 'index.html'), headers={'Cache-Control': 'no-cache'})

    async def hub(self, req):
        return web.json_response({'hub': True})

    async def trips_list(self, req):
        return web.json_response(self.trips.list()[:200])

    async def trip_file(self, req):
        name = os.path.basename(req.match_info['name'])
        path = os.path.join(self.trips.dir, name)
        if not name.endswith('.csv') or not os.path.exists(path):
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={'Content-Disposition': f'attachment; filename="{name}"'})

    async def ws(self, req):
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(req)
        self.clients.add(ws)
        await ws.send_str(json.dumps(self.status()))
        await ws.send_str(json.dumps({'type': 'logs', 'lines': list(self.logs)}))
        await ws.send_str(json.dumps({'type': 'trips', 'list': self.trips.list()[:50]}))
        if self.connected and self.engine and self.engine.state:
            await ws.send_str(json.dumps({'type': 'state', 's': {k: v for k, v in self.engine.state.items() if v is not None}}))
        try:
            async for msg in ws:
                try:
                    m = json.loads(msg.data)
                except Exception:
                    continue
                if m.get('cmd') == 'record':
                    self.set_record(bool(m.get('on')))
                elif m.get('cmd') == 'auto':
                    self.set_auto(bool(m.get('on')))
                elif m.get('cmd') == 'codes':
                    if self.connected:
                        self.ask_codes()
                    else:
                        await ws.send_str(json.dumps({'type': 'log', 'text': time.strftime('%H:%M:%S  ') + 'The van isn’t connected, so codes can’t be read now.'}))
        finally:
            self.clients.discard(ws)
        return ws

    async def main(self):
        self.loop = asyncio.get_running_loop()
        app = web.Application()
        app.add_routes([web.get('/', self.index), web.get('/hub.json', self.hub), web.get('/ws', self.ws),
                        web.get('/trips', self.trips_list), web.get('/trips/{name}', self.trip_file)])
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, '0.0.0.0', int(os.environ.get('VAN_PORT', 8099))).start()
        self.say(f"Van OBD started ({self.opts['connection']} connection). Trips are saved in {SHARE}.")
        import signal
        def stop():
            async def bye():
                try:
                    if self.link:
                        await asyncio.wait_for(self.link.close(), 5)   # let the adapter go, so it's found after a restart
                except Exception:
                    pass
                if self.trips.cur:
                    self.trips.cur['file'].flush()
                self.ha.close()
                os._exit(0)
            self.loop.create_task(bye())
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.loop.add_signal_handler(sig, stop)
        self.loop.create_task(self.run_uploads())
        await self.run_adapter()


if __name__ == '__main__':
    asyncio.run(App().main())
