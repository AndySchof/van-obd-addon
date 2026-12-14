"""OBD-II engine: connect, find the engine unit, poll readings, sanity-check them, work out boost/torque/EGR.
A port of the browser dashboard's logic (van-dashboard/index.html) so both give the same numbers."""
import asyncio
import statistics
import time

from elm import hex_bytes, LinkError, AdapterStuck

u16 = lambda a, b: a * 256 + b
def s16(a, b):
    v = u16(a, b)
    return v - 65536 if v > 32767 else v

def _when(cond, d):
    return d if cond else {}

# Standard mode 01 readings: (data bytes needed, decoder of the bytes after "41 XX").
PIDS = {
    '0C': (2, lambda d: {'rpm': u16(d[0], d[1]) / 4}),
    '0D': (1, lambda d: {'speed': d[0]}),
    '04': (1, lambda d: {'load': d[0] * 100 / 255}),
    '0B': (1, lambda d: {'map': d[0]}),
    '87': (5, lambda d: _when(d[0] & 1, {'map': u16(d[1], d[2]) / 32})),
    '70': (9, lambda d: {**_when(d[0] & 1, {'boostCmd': u16(d[1], d[2]) / 32}), **_when(d[0] & 2, {'boostAct': u16(d[3], d[4]) / 32})}),
    '33': (1, lambda d: {'baro': d[0]}),
    '05': (1, lambda d: {'coolant': d[0] - 40}),
    '0F': (1, lambda d: {'iat': d[0] - 40}),
    '5C': (1, lambda d: {'oil': d[0] - 40}),
    '46': (1, lambda d: {'ambient': d[0] - 40}),
    '10': (2, lambda d: {'maf': u16(d[0], d[1]) / 100}),
    '23': (2, lambda d: {'rail': u16(d[0], d[1]) * 10 / 100}),
    '2C': (1, lambda d: {'egrCmd': d[0] * 100 / 255}),
    '2D': (1, lambda d: {'egrErr': (d[0] - 128) * 100 / 128}),
    '42': (2, lambda d: {'volts': u16(d[0], d[1]) / 1000}),
    '2F': (1, lambda d: {'fuel': d[0] * 100 / 255}),
    '7A': (7, lambda d: _when(d[0] & 1, {'dpfDp': s16(d[1], d[2]) / 100})),
    '7C': (5, lambda d: {**_when(d[0] & 1, {'dpfIn': u16(d[1], d[2]) / 10 - 40}), **_when(d[0] & 2, {'dpfOut': u16(d[3], d[4]) / 10 - 40})}),
    '69': (3, lambda d: {**_when(d[0] & 1, {'egrCmd': d[1] * 100 / 255}), **_when(d[0] & 2, {'egrActRaw': d[2] * 100 / 255})}),
    '6B': (2, lambda d: _when(d[0] & 1, {'egrTemp': d[1] - 40})),
    '6A': (3, lambda d: {'throttle': d[2] * 100 / 255} if d[0] & 2 else _when(d[0] & 1, {'throttle': d[1] * 100 / 255})),
    '66': (3, lambda d: _when(d[0] & 1, {'maf': u16(d[1], d[2]) / 32})),
    '61': (1, lambda d: {'torqueDemand': d[0] - 125}),
    '62': (1, lambda d: {'torquePct': d[0] - 125}),
    '63': (2, lambda d: {'torqueRef': u16(d[0], d[1])}),
    '5E': (2, lambda d: {'fuelRate': u16(d[0], d[1]) / 20}),
    'A4': (2, lambda d: _when(d[0] & 3, {'gear': d[1] >> 4})),
    'A6': (4, lambda d: {'odo': (d[0] * 16777216 + d[1] * 65536 + d[2] * 256 + d[3]) / 10}),
    '85': (6, lambda d: {'adblue': d[5] * 100 / 255}),
    '8B': (3, lambda d: {**_when(d[0] & 1, {'regen': d[1] & 1}), **_when(d[0] & 0x10, {'regenPct': d[2] * 100 / 255})}),
}
# The preferred source for a value, and what to fall back to if it turns out empty on this engine
# (some engines list PID 70 as supported but never fill in actual boost).
PROVIDES = {'70': 'boostAct', '87': 'map', '10': 'maf'}
FALLBACK = {'70': ['87', '0B'], '87': ['0B'], '10': ['66']}
FAST = ['0C', '70', '87', '0B', '0D', '04', '69', '2C', '2D', '10', '66']
BASES = ['00', '20', '40', '60', '80', 'A0', 'C0']

# A reading that jumps somewhere impossible is only believed once three in a row agree.
ODD = {
    'rpm': (150, lambda v, s: (v < 300 and ((s.get('rpm') or 0) > 600 or (s.get('speed') or 0) > 5)) or (s.get('rpm') is not None and abs(v - s['rpm']) > 2000)),
    'map': (8, lambda v, s: v < 50 or (s.get('map') is not None and abs(v - s['map']) > 80)),
    'boostAct': (8, lambda v, s: v < 50 or (s.get('boostAct') is not None and abs(v - s['boostAct']) > 80)),
    'speed': (5, lambda v, s: s.get('speed') is not None and abs(v - s['speed']) > 40),
}


def dtc(a, b):
    return 'PCBU'[a >> 6] + str((a >> 4) & 3) + '%X' % (a & 15) + '%02X' % b


def readiness(d):
    """Emissions self-tests from PID 01."""
    if not d or len(d) < 4:
        return None
    diesel = bool(d[1] & 8)
    names = ({0: 'Catalyst', 1: 'NOx / AdBlue system', 3: 'Boost pressure', 5: 'Exhaust gas sensor', 6: 'DPF', 7: 'EGR'} if diesel else
             {0: 'Catalyst', 1: 'Heated catalyst', 2: 'Evaporative system', 3: 'Secondary air', 5: 'Oxygen sensor', 6: 'Oxygen sensor heater', 7: 'EGR / variable valve timing'})
    tests = []
    for n, b in (('Misfire', 0), ('Fuel system', 1), ('Components', 2)):
        if d[1] & (1 << b):
            tests.append({'name': n, 'done': not d[1] & (16 << b)})
    for b, n in names.items():
        if d[2] & (1 << b):
            tests.append({'name': n, 'done': not d[3] & (1 << b)})
    waiting = [t['name'] for t in tests if not t['done']]
    return {'mil': bool(d[0] & 0x80), 'count': d[0] & 0x7f, 'tests': tests,
            'summary': f"Emissions self-tests: {len(tests) - len(waiting)} of {len(tests)} complete" + (f" – not yet run: {', '.join(waiting)}" if waiting else '') + '.'}


class Engine:
    def __init__(self, link, log, engine_litres=2.0):
        self.link, self.log, self.engine_litres = link, log, engine_litres
        self.use_hdr, self.hdr_len, self.ecu, self.sfx = False, 3, None, '1'
        self.is_can = True
        self.supported, self.extras, self.vin, self.ready = set(), [], '', None
        self.state, self.pending, self.ignored = {}, {}, 0
        self.egr = Egr(engine_litres)

    # ----- reply parsing -----
    def can_messages(self, raw):
        m = {}
        for line in raw.replace('\r', '\n').split('\n'):
            s = ''.join(line.split()).upper()
            if not s or any(c not in '0123456789ABCDEF' for c in s) or len(s) < self.hdr_len + 4:
                continue
            h, b = s[:self.hdr_len], hex_bytes(s[self.hdr_len:])
            kind = b[0] >> 4
            if kind == 0:
                m[h] = [b[0] & 15, b[1:]]
            elif kind == 1:
                m[h] = [((b[0] & 15) << 8) | b[1], b[2:]]
            elif kind == 2 and h in m:
                m[h][1] += b[1:]
        return [(h, x[1][:x[0]]) for h, x in m.items()]

    def parse01(self, raw, pid, frm='engine'):
        frm = self.ecu if frm == 'engine' else frm
        want = int(pid, 16)
        if self.use_hdr:
            ms = [(h, b) for h, b in self.can_messages(raw) if len(b) > 1 and b[0] == 0x41 and b[1] == want]
            m = next((x for x in ms if x[0] == frm), None) if frm else (ms[0] if ms else None)
            return m[1][2:] if m else None
        for line in raw.replace('\r', '\n').split('\n'):
            line = line.strip()
            if len(line) > 2 and line[1] == ':':
                line = line[2:]
            b = hex_bytes(line)
            for i in range(len(b) - 1):
                if b[i] == 0x41 and b[i + 1] == want:
                    return b[i + 2:]
        return None

    def req_id(self, h):
        return '%X' % (int(h, 16) - 8) if self.hdr_len == 3 else 'DA' + h[6:] + 'F1'

    # ----- connecting -----
    async def discover(self):
        by = {}
        for base in BASES:
            raw = await self.link.send('01' + base, 10 if base == '00' else 3)
            if self.use_hdr:
                answers = [(h, b[2:]) for h, b in self.can_messages(raw) if len(b) > 5 and b[0] == 0x41 and b[1] == int(base, 16)]
            else:
                d = self.parse01(raw, base, None)
                answers = [('', d)] if d and len(d) >= 4 else []
            more = False
            for h, d in answers:
                st = by.setdefault(h, set())
                for i in range(32):
                    if d[i >> 3] & (0x80 >> (i & 7)):
                        st.add('%02X' % (int(base, 16) + i + 1))
                more = more or bool(d[3] & 1)
            if not more:
                break
        return by

    async def connect(self):
        for c in ('ATZ', 'ATE0', 'ATL0', 'ATS0', 'ATH0', 'ATAT1', 'ATSP0'):
            r = await self.link.send(c, 4 if c == 'ATZ' else 2)
            if c == 'ATZ':
                if r == 'TIMEOUT':   # a half-awake adapter sometimes needs a second reset
                    await self.link.send('ATWS', 3)
                    r = await self.link.send('ATZ', 6)
                if r == 'TIMEOUT':
                    raise AdapterStuck('Adapter connected but is not answering commands')
                self.log('Adapter: ' + ' '.join(r.split()))
        if not self.parse01(await self.link.send('0100', 10), '00', None):
            raise LinkError('The van didn’t answer (ignition off?)')
        proto = (await self.link.send('ATDPN')).strip()
        self.is_can = proto[-1:].upper() in '6789ABC'
        if self.is_can:
            self.hdr_len = 8 if proto[-1:] in '79' else 3
            await self.link.send('ATH1')
            self.use_hdr = True
        by = await self.discover()
        if self.use_hdr:
            units = list(by)
            eng = next((h for h in units if h in ('7E8', '18DAF110')), None) or max(units, key=lambda h: len(by[h]), default=None)
            if eng:
                self.ecu = eng
                if self.hdr_len == 8:
                    await self.link.send('ATCP18')
                r = await self.link.send('ATSH' + self.req_id(eng))
                self.sfx = '1' if 'OK' in r else ''
                self.supported = by[eng]
                for h, st in by.items():
                    if h != eng:
                        for p in sorted(st):
                            if p in PIDS and p not in self.supported and not any(x[1] == p for x in self.extras):
                                self.extras.append((h, p))
                self.log('Units answering: ' + ', '.join(f"{h}{' (engine)' if h == eng else ''} – {len(by[h])} readings" for h in units) + '. Reading the engine on its own.')
                if self.extras:
                    self.log('Also reading from other units: ' + ', '.join(f'{p} from {h}' for h, p in self.extras) + '.')
            else:
                self.use_hdr = False
                await self.link.send('ATH0')
        else:
            self.supported = by.get('', set())
        mine = [p for p in PIDS if p in self.supported]
        self.log(f"Connected (protocol {proto}). The engine offers {len(self.supported)} standard readings; using {len(mine)}: {' '.join(mine)}")
        if self.use_hdr:
            m = next((b for h, b in self.can_messages(await self.link.send('0902', 3)) if h == self.ecu and b and b[0] == 0x49), None)
            self.vin = ''.join(chr(c) for c in m[3:] if 32 < c < 127) if m else ''
            if self.vin:
                self.log('VIN: ' + self.vin)
        if '01' in self.supported:
            self.ready = readiness(self.parse01(await self.link.send('0101' + self.sfx, 2), '01'))
            if self.ready:
                self.log(self.ready['summary'])
        self._plan(mine)

    def _plan(self, mine):
        better = lambda p: (p == '0B' and ('87' in mine or '70' in mine)) or (p == '87' and '70' in mine) or (p == '66' and '10' in mine)
        self.mine = mine
        self.tries, self.works, self.checked = {}, set(), set()
        self.fast = [p for p in FAST if p in mine and not better(p) and not (p in ('2C', '2D') and '69' in mine)]
        self.slow = [p for p in mine if p not in self.fast and not better(p) and p != '01']
        if '42' not in mine:
            self.slow.append('RV')
        self.slow += self.extras
        self.si, self.last_rv = 0, 0

    def _fall_back(self, pid):
        """pid never delivered its main value: also read the next best source (keeping pid if it gives anything else,
        e.g. PID 70's boost target)."""
        self.checked.add(pid)
        alt = next((a for a in FALLBACK.get(pid, []) if a in self.mine and a not in self.fast), None)
        keep = pid == '70' and self.state.get('boostCmd') is not None
        if not keep and pid in self.fast:
            self.fast.remove(pid)
        if alt:
            self.fast.insert(1, alt)
            if alt in self.slow:
                self.slow.remove(alt)
            self.log(f"Reading {pid} doesn't give {PROVIDES[pid]} on this engine – using {alt} instead.")
        else:
            self.log(f"Reading {pid} doesn't give {PROVIDES[pid]} on this engine, and there's no other source for it.")

    # ----- polling -----
    async def cycle(self):
        """One round: every fast reading plus the next slow one. Returns the number of answers."""
        batch = self.fast + ([self.slow[self.si % len(self.slow)]] if self.slow else [])
        self.si += 1
        got = 0
        for p in batch:
            if p == 'RV':
                if time.monotonic() - self.last_rv > 3:
                    try:
                        self.state['volts'] = float((await self.link.send('ATRV')).strip().rstrip('Vv'))
                    except ValueError:
                        pass
                    self.last_rv = time.monotonic()
                continue
            if isinstance(p, tuple):
                h, pid = p
                await self.link.send('ATSH' + self.req_id(h))
                d = self.parse01(await self.link.send('01' + pid + '1', 1), pid, h)
                await self.link.send('ATSH' + self.req_id(self.ecu))
            else:
                pid = p
                d = self.parse01(await self.link.send('01' + pid + self.sfx, 1), pid)
            if d and len(d) >= PIDS[pid][0]:
                vals = PIDS[pid][1](d)
                self.accept(vals)
                got += 1
                if PROVIDES.get(pid) in vals:
                    self.works.add(pid)
            elif d and pid in PROVIDES and pid not in self.tries:
                self.log(f'Reading {pid} answered with fewer bytes than expected: ' + ' '.join('%02X' % b for b in d))
            if pid in PROVIDES and not isinstance(p, tuple):
                self.tries[pid] = self.tries.get(pid, 0) + 1
                if self.tries[pid] >= 15 and pid not in self.works and pid not in self.checked:
                    self._fall_back(pid)
        self.derive()
        return got

    def accept(self, vals):
        for k, v in vals.items():
            rule = ODD.get(k)
            if rule and v is not None and rule[1](v, self.state):
                p = self.pending.get(k)
                n = p[1] + 1 if p and abs(p[0] - v) <= rule[0] else 1
                self.pending[k] = (v, n)
                if n < 3:
                    self.ignored += 1
                    continue
            self.pending.pop(k, None)
            self.state[k] = v

    def derive(self):
        s = self.state
        baro = s.get('baro') or 101.3
        ab = s.get('boostAct', s.get('map'))
        s['boost'] = (ab - baro) / 100 if ab is not None else None
        s['target'] = (s['boostCmd'] - baro) / 100 if s.get('boostCmd') is not None else None
        s['torque'] = max(0, s['torquePct']) / 100 * s['torqueRef'] if s.get('torquePct') is not None and s.get('torqueRef') else None
        s['power'] = s['torque'] * s['rpm'] / 7121 if s.get('torque') is not None and s.get('rpm') is not None else None
        s['mpg'] = min(99, s['speed'] / s['fuelRate'] * 2.825) if (s.get('fuelRate') or 0) > 0.2 and (s.get('speed') or 0) > 5 else None
        if s.get('egrActRaw') is not None:
            s['egrAct'] = s['egrActRaw']
        elif s.get('egrCmd') is not None and s.get('egrErr') is not None:
            s['egrAct'] = None if s['egrCmd'] < 0.5 else max(0, s['egrCmd'] * (1 + s['egrErr'] / 100))
        s['egrFlow'] = self.egr.update(time.monotonic(), s)

    async def read_codes(self):
        out = {}
        for mode, key in (('03', 'stored'), ('07', 'pending'), ('0A', 'permanent')):
            svc = int(mode, 16) + 0x40
            raw = await self.link.send(mode, 5)
            if self.use_hdr:
                b = next((b for h, b in self.can_messages(raw) if h == self.ecu and b and b[0] == svc), [])
            else:
                b = hex_bytes(''.join(l.strip()[2:] if len(l.strip()) > 2 and l.strip()[1] == ':' else l for l in raw.replace('\r', '\n').split('\n')))
            b = b[b.index(svc) + 1:] if svc in b else []
            if self.is_can and b:
                b = b[1:]
            out[key] = [dtc(b[j], b[j + 1]) for j in range(0, len(b) - 1, 2) if b[j] or b[j + 1]]
        if '01' in self.supported:
            self.ready = readiness(self.parse01(await self.link.send('0101' + self.sfx, 2), '01')) or self.ready
        out['ready'] = self.ready
        return out


class Egr:
    """EGR health. Exhaust gas in the intake is estimated from fresh air: the engine breathes a known volume per turn
    (engine size × rpm at the manifold's pressure and temperature). With the valve shut nearly all of it is fresh air,
    which the air flow meter measures; when it opens, exhaust gas takes up part of that space."""

    def __init__(self, litres=2.0):
        self.litres = litres
        self.reset()

    def reset(self):
        self.shut, self.open, self.gaps, self.steps = [], [], [], []
        self.step = self.last_cmd = self.steady_from = self.ema = None
        self.cmd_seen = 0

    def fill(self, s):
        mp = s.get('boostAct', s.get('map'))
        if not ((s.get('rpm') or 0) > 600 and (mp or 0) > 50 and (s.get('maf') or 0) > 0 and s.get('iat') is not None):
            return None
        could = s['rpm'] / 120 * self.litres / 1000 * mp * 1000 / (287 * (s['iat'] + 273)) * 1000
        return s['maf'] / could

    def update(self, t, s):
        cmd, act = s.get('egrCmd'), s.get('egrAct')
        if cmd is None:
            return None
        if cmd >= 2:
            self.cmd_seen += 1
        f = self.fill(s)
        shut = cmd < 2 and (act is None or act < 3)
        if f is not None and shut:
            self.shut = (self.shut + [f])[-600:]
        flow = None
        if f is not None and len(self.shut) >= 30:
            base = statistics.median(self.shut)
            rate = max(0, min(60, (1 - f / base) * 100))
            self.ema = rate if self.ema is None else self.ema + (rate - self.ema) * 0.3
            flow = self.ema
        if f is not None and cmd >= 15:
            self.open = (self.open + [(cmd, f)])[-3000:]
        if self.last_cmd is None or abs(cmd - self.last_cmd) >= 2:
            self.steady_from = t
        if act is not None and t - self.steady_from >= 2:
            self.gaps = (self.gaps + [abs(act - cmd)])[-2000:]
        if self.last_cmd is not None and abs(cmd - self.last_cmd) >= 10 and s.get('egrActRaw') is not None:
            self.step = (t, cmd)
        if self.step and act is not None:
            if abs(act - self.step[1]) < 5:
                self.steps.append(t - self.step[0]); self.step = None
            elif t - self.step[0] > 5:
                self.steps.append(float('inf')); self.step = None
        self.last_cmd = cmd
        return flow

    def summary(self):
        """Short results for a trip: dict of findings (None where there isn't enough data)."""
        out = {}
        if len(self.gaps) >= 15:
            out['egr_valve_gap'] = round(sum(self.gaps) / len(self.gaps), 1)
        done = [x for x in self.steps if x != float('inf')]
        if len(self.steps) >= 3:
            out['egr_slow_moves'] = len(self.steps) - len(done)
            out['egr_response_s'] = round(statistics.median(done), 1) if done else None
        if len(self.open) >= 20 and len(self.shut) >= 30:
            base = statistics.median(self.shut)
            out['egr_flow_pct'] = round(statistics.median(max(0, (1 - f / base) * 100) for _, f in self.open))
            out['egr_asked_pct'] = round(statistics.median(c for c, _ in self.open))
        g, f = out.get('egr_valve_gap'), out.get('egr_flow_pct')
        if f is not None and out['egr_asked_pct'] >= 20 and f < 5:
            out['egr_verdict'] = 'Valve opens but little gas flows – possible blocked cooler or passages'
        elif g is not None and g > 10:
            out['egr_verdict'] = 'Valve not reaching its target'
        elif out.get('egr_slow_moves') and out['egr_slow_moves'] > len(self.steps) * 0.3:
            out['egr_verdict'] = 'Valve slow to move'
        elif f is not None or g is not None:
            out['egr_verdict'] = 'OK'
        elif not self.cmd_seen:
            out['egr_verdict'] = 'EGR not used on this trip'
        else:
            out['egr_verdict'] = 'Not enough data'
        return out
