"""Trip logs: one CSV per trip (same columns as the browser dashboard, so Replay works) plus a summary list."""
import csv
import json
import os
from datetime import datetime, timezone

KEYS = ['time', 'rpm', 'speed', 'load', 'boost', 'target', 'map', 'baro', 'maf', 'rail', 'coolant', 'oil', 'iat', 'ambient',
        'egrCmd', 'egrErr', 'egrAct', 'egrFlow', 'egrTemp', 'throttle', 'dpfDp', 'dpfIn', 'dpfOut', 'volts', 'fuel',
        'gear', 'torque', 'power', 'torquePct', 'torqueDemand', 'torqueRef', 'fuelRate', 'mpg', 'adblue', 'regen', 'regenPct', 'odo']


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
                    'max': {}, 'odo0': None, 'odo1': None, 'moving_s': 0.0}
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
        if c['last_t'] is not None:
            dt = min(t - c['last_t'], 5)
            c['km'] += (s.get('speed') or 0) * dt / 3600
            c['fuel_l'] += (s.get('fuelRate') or 0) * dt / 3600
            if (s.get('speed') or 0) > 2:
                c['moving_s'] += dt
        c['last_t'] = t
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
        mins = (datetime.now() - c['start']).total_seconds() / 60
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
        summary.update(extra or {})
        summary['headline'] = f"{c['start']:%d %b %H:%M} · {mi:.1f} mi · {mins:.0f} min" + (f" · {summary['mpg']} mpg" if summary['mpg'] else '')
        trips = [summary] + self.list()
        with open(self.index_file, 'w') as f:
            json.dump(trips[:500], f, indent=1)
        return summary
