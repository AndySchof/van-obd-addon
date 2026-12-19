"""Trip logs: one CSV per trip (same columns as the browser dashboard, so Replay works) plus a summary list."""
import csv
import json
import os
from datetime import datetime, timezone

KEYS = ['time', 'rpm', 'speed', 'load', 'boost', 'target', 'map', 'baro', 'maf', 'rail', 'coolant', 'oil', 'iat', 'ambient',
        'egrCmd', 'egrErr', 'egrAct', 'egrFlow', 'egrTemp', 'throttle', 'dpfDp', 'dpfIn', 'dpfOut', 'volts', 'fuel',
        'gear', 'torque', 'power', 'torquePct', 'torqueDemand', 'torqueRef', 'fuelRate', 'mpg', 'adblue', 'regen', 'regenPct', 'odo']


WARM = 70   # °C counted as 'warm' for like-for-like figures (this van's engine runs at 76-79 °C, so 80 was never reached)


def _avg(xs, dp=1):
    return round(sum(xs) / len(xs), dp) if len(xs) >= 10 else None


class Health:
    """Like-for-like numbers per trip, so trips can be compared week to week: each is only measured in the same
    conditions (full load in the mid-range, steady cruising once warm (70 °C+), the first seconds after starting)."""
    def __init__(self):
        self.full_short, self.full_boost, self.cruise_cool, self.cruise_oil, self.cruise_dpf, self.cruise_iat = [], [], [], [], [], []
        self.run_volts, self.start_volts, self.cool_drive = [], [], []
        self.cold_t = self.warm_t = None
        self.regen_on, self.regens, self.regen_s, self.idle_s, self.run_s, self.full_s = False, 0, 0.0, 0.0, 0.0, 0.0
        self.t0 = None

    def add(self, s, t, dt):
        rpm, speed, load = s.get('rpm') or 0, s.get('speed') or 0, s.get('load') or 0
        cool = s.get('coolant')
        if self.t0 is None:
            self.t0 = t
        if rpm > 400:
            self.run_s += dt
            if speed < 2:
                self.idle_s += dt
            if s.get('volts') is not None:
                (self.start_volts if t - self.t0 < 60 else self.run_volts).append(s['volts'])
        if cool is not None:
            if self.cold_t is None and cool < 60:
                self.cold_t = t
            if self.cold_t is not None and self.warm_t is None and cool >= WARM:
                self.warm_t = t
        if load > 85 and 1800 <= rpm <= 3200 and s.get('boost') is not None:
            self.full_boost.append(s['boost'])   # vans that don't report a target: compare actual boost trip to trip
            self.full_s += dt
            if s.get('target') is not None:
                self.full_short.append(s['target'] - s['boost'])
        if cool is not None and speed > 30:
            self.cool_drive.append(cool)
        warm = cool is not None and cool >= WARM
        if warm and 80 <= speed <= 115 and load < 70:   # steady main-road / motorway cruising
            self.cruise_cool.append(cool)
            for k, lst in (('oil', self.cruise_oil), ('iat', self.cruise_iat)):
                if s.get(k) is not None:
                    lst.append(s[k])
            if s.get('dpfDp') is not None:
                self.cruise_dpf.append(s['dpfDp'] * 10)   # kPa -> mbar
        if s.get('regen') is not None:
            if s['regen'] and not self.regen_on:
                self.regens += 1
            if s['regen']:
                self.regen_s += dt
            self.regen_on = bool(s['regen'])

    def summary(self):
        f = self.full_short
        return {
            'h_boost_short_bar': _avg(f, 2),   # average shortfall of boost vs target at full load, 1800-3200 rpm
            'h_boost_short_pct': round(100 * sum(1 for x in f if x > 0.2) / len(f)) if len(f) >= 10 else None,
            'h_fullload_s': round(self.full_s),
            'h_fullload_boost_bar': _avg(self.full_boost, 2),   # average boost at full load, 1800-3200 rpm
            'h_fullload_boost_max': round(max(self.full_boost), 2) if len(self.full_boost) >= 10 else None,
            'h_max_coolant_drive': round(max(self.cool_drive)) if self.cool_drive else None,
            'h_cruise_coolant': _avg(self.cruise_cool), 'h_cruise_oil': _avg(self.cruise_oil),
            'h_cruise_iat': _avg(self.cruise_iat), 'h_cruise_dpf_mbar': _avg(self.cruise_dpf, 0),
            'h_warmup_min': round((self.warm_t - self.cold_t) / 60, 1) if self.cold_t is not None and self.warm_t else None,
            'h_start_volts': round(min(self.start_volts), 2) if self.start_volts else None,
            'h_run_volts': _avg(self.run_volts, 2),
            'h_idle_pct': round(100 * self.idle_s / self.run_s) if self.run_s > 60 else None,
            'h_regens': self.regens, 'h_regen_min': round(self.regen_s / 60, 1),
        }


class Trips:
    def __init__(self, folder):
        self.dir = folder
        os.makedirs(folder, exist_ok=True)
        self.index_file = os.path.join(folder, 'trips.json')
        self.cur = None

    def list(self):
        try:
            with open(self.index_file) as f:
                return json.load(f)
        except Exception:
            return []

    def mark(self, file, **fields):
        trips = self.list()
        for t in trips:
            if t.get('file') == file:
                t.update(fields)
        with open(self.index_file, 'w') as f:
            json.dump(trips, f, indent=1)

    def start(self, vin=''):
        now = datetime.now()
        name = f"van-trip-{(vin[-6:] + '-') if vin else ''}{now:%Y-%m-%d-%H%M}.csv"
        f = open(os.path.join(self.dir, name), 'w', newline='')
        w = csv.writer(f)
        w.writerow(KEYS)
        self.cur = {'name': name, 'file': f, 'w': w, 'start': now, 'last_t': None, 'rows': 0, 'km': 0.0, 'fuel_l': 0.0,
                    'max': {}, 'gaps': 0, 't0': None, 'odo0': None, 'odo1': None, 'moving_s': 0.0, 'health': Health(), 'vin': vin}
        return name

    def add(self, s, t):
        c = self.cur
        if not c:
            return
        row = [datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')]
        for k in KEYS[1:]:
            v = s.get(k)
            row.append('' if v is None else (round(v, 3) if isinstance(v, float) else v))
        c['w'].writerow(row)
        c['rows'] += 1
        if c['rows'] % 50 == 0:
            c['file'].flush()
        if c['t0'] is None:
            c['t0'] = t
        if c['last_t'] is not None and 2 < t - c['last_t'] < 300:   # a dropout: no reading for over 2 s while connected
            c['gaps'] += 1
        dt = min(t - c['last_t'], 5) if c['last_t'] is not None else 0
        c['health'].add(s, t, dt)
        if c['last_t'] is not None:
            c['km'] += (s.get('speed') or 0) * dt / 3600
            c['fuel_l'] += (s.get('fuelRate') or 0) * dt / 3600
            if (s.get('speed') or 0) > 2:
                c['moving_s'] += dt
        c['last_t'] = t
        c['end'] = datetime.now()
        for k in ('speed', 'rpm', 'boost', 'coolant', 'oil', 'egrTemp', 'power', 'torque'):
            if s.get(k) is not None:
                c['max'][k] = max(c['max'].get(k, s[k]), s[k])
        if s.get('odo') is not None:
            c['odo0'] = c['odo0'] if c['odo0'] is not None else s['odo']
            c['odo1'] = s['odo']

    def live(self):
        c = self.cur
        if not c:
            return {'text': 'Not recording', 'recording': False}
        mins = (datetime.now() - c['start']).total_seconds() / 60
        mi = c['km'] * 0.621371
        return {'text': f'Recording · {mins:.0f} min · {mi:.1f} mi', 'recording': True, 'file': c['name'],
                'minutes': round(mins, 1), 'miles': round(mi, 1)}

    def stop(self, extra=None):
        c = self.cur
        if not c:
            return None
        self.cur = None
        c['file'].close()
        path = os.path.join(self.dir, c['name'])
        if c['rows'] < 5:
            os.remove(path)
            return None
        km = (c['odo1'] - c['odo0']) if c['odo0'] is not None and c['odo1'] and c['odo1'] > c['odo0'] else c['km']
        mi = km * 0.621371
        mins = (c.get('end', datetime.now()) - c['start']).total_seconds() / 60   # to the last reading, not the 10-min wait after
        mx = c['max']
        summary = {
            'file': c['name'], 'start': c['start'].isoformat(timespec='minutes'), 'minutes': round(mins, 1), 'miles': round(mi, 1),
            'avg_mph': round(mi / (c['moving_s'] / 3600), 0) if c['moving_s'] > 60 else None,
            'max_mph': round(mx['speed'] * 0.621371) if 'speed' in mx else None,
            'max_rpm': round(mx['rpm']) if 'rpm' in mx else None,
            'max_boost_bar': round(mx['boost'], 2) if 'boost' in mx else None,
            'max_coolant': round(mx['coolant']) if 'coolant' in mx else None,
            'max_oil': round(mx['oil']) if 'oil' in mx else None,
            'max_power_hp': round(mx['power']) if 'power' in mx else None,
            'fuel_litres': round(c['fuel_l'], 1) if c['fuel_l'] > 0.05 else None,
            'mpg': round(mi / (c['fuel_l'] / 4.54609), 1) if c['fuel_l'] > 0.2 else None,
        }
        span = (c['last_t'] - c['t0']) if c['t0'] is not None and c['last_t'] else 0
        summary['readings_per_s'] = round(c['rows'] / span, 1) if span > 30 else None   # adapter benchmark
        summary['dropouts'] = c['gaps']
        summary.update(c['health'].summary())
        summary['vin6'] = c['vin'][-6:] if c['vin'] else ''
        summary.update(extra or {})
        summary['headline'] = f"{c['start']:%d %b %H:%M} · {mi:.1f} mi · {mins:.0f} min" + (f" · {summary['mpg']} mpg" if summary['mpg'] else '')
        trips = [summary] + self.list()
        with open(self.index_file, 'w') as f:
            json.dump(trips[:500], f, indent=1)
        return summary
