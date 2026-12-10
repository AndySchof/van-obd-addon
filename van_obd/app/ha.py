"""Home Assistant entities over MQTT discovery: live engine sensors, Record and Auto-record switches,
a Read fault codes button, and Last trip / Fault codes sensors (details in attributes)."""
import json
import logging

import paho.mqtt.client as mqtt

log = logging.getLogger('van_obd')
P = 'van_obd'
DEVICE = {'identifiers': ['van_obd'], 'name': 'Van OBD', 'manufacturer': 'Van OBD add-on', 'model': 'OBD-II adapter'}

# key, name, unit, device_class, icon, decimals. Live readings go unavailable when the van is off.
LIVE = [
    ('rpm', 'Engine speed', 'rpm', None, 'mdi:gauge', 0),
    ('speed_mph', 'Road speed', 'mph', 'speed', 'mdi:speedometer', 0),
    ('boost', 'Turbo boost', 'bar', 'pressure', 'mdi:turbine', 2),
    ('target', 'Turbo boost target', 'bar', 'pressure', 'mdi:turbine', 2),
    ('load', 'Engine load', '%', None, 'mdi:engine', 0),
    ('coolant', 'Coolant temperature', '°C', 'temperature', 'mdi:coolant-temperature', 0),
    ('oil', 'Oil temperature', '°C', 'temperature', 'mdi:oil-temperature', 0),
    ('iat', 'Intake air temperature', '°C', 'temperature', 'mdi:thermometer', 0),
    ('maf', 'Air flow', 'g/s', None, 'mdi:weather-windy', 1),
    ('rail', 'Fuel rail pressure', 'bar', 'pressure', 'mdi:gas-station', 0),
    ('volts', 'Battery (engine)', 'V', 'voltage', 'mdi:car-battery', 1),
    ('gear', 'Gear', None, None, 'mdi:car-shift-pattern', 0),
    ('torque', 'Torque', 'N·m', None, 'mdi:rotate-right', 0),
    ('power', 'Power', 'hp', None, 'mdi:flash', 0),
    ('fuelRate', 'Fuel use', 'L/h', None, 'mdi:fuel', 1),
    ('mpg', 'Economy', 'mpg', None, 'mdi:leaf', 0),
    ('egrCmd', 'EGR asked', '%', None, 'mdi:valve', 0),
    ('egrAct', 'EGR actual', '%', None, 'mdi:valve', 0),
    ('egrFlow', 'EGR gas in intake (estimate)', '%', None, 'mdi:molecule-co2', 0),
    ('egrTemp', 'EGR gas temperature', '°C', 'temperature', 'mdi:thermometer-high', 0),
    ('dpfDp', 'DPF pressure', 'mbar', 'pressure', 'mdi:air-filter', 0),
    ('regen', 'DPF regeneration', None, None, 'mdi:fire', 0),
]
# These keep their last value while the van is off.
KEEP = [
    ('fuel', 'Fuel level', '%', None, 'mdi:gas-station', 0),
    ('adblue', 'AdBlue level', '%', None, 'mdi:water', 0),
    ('regenPct', 'DPF regeneration due', '%', None, 'mdi:fire-alert', 0),
    ('odo_mi', 'Mileage', 'mi', 'distance', 'mdi:counter', 0),
]


def ha_values(s):
    """Live state → the numbers Home Assistant shows (UK units)."""
    out = {}
    for k, *_rest, dp in LIVE + KEEP:
        src = {'speed_mph': 'speed', 'odo_mi': 'odo'}.get(k, k)
        v = s.get(src)
        if v is None:
            continue
        if k == 'speed_mph':
            v *= 0.621371
        if k == 'odo_mi':
            v *= 0.621371
        if k == 'dpfDp':
            v *= 10
        out[k] = round(v, dp) if dp else int(round(v))
    return out


class HA:
    def __init__(self, cfg, on_record, on_auto, on_codes):
        self.on_record, self.on_auto, self.on_codes = on_record, on_auto, on_codes
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='van_obd_addon')
        if cfg.get('username'):
            self.c.username_pw_set(cfg['username'], cfg.get('password'))
        self.c.will_set(f'{P}/status', 'offline', retain=True)
        self.c.on_connect = self._connected
        self.c.on_message = self._message
        self.c.connect_async(cfg.get('host', 'core-mosquitto'), int(cfg.get('port', 1883)))
        self.c.loop_start()
        self.last = {}

    def _connected(self, c, *_):
        log.info('Connected to MQTT')
        self._discovery()
        c.publish(f'{P}/status', 'online', retain=True)
        c.subscribe([(f'{P}/record/set', 0), (f'{P}/auto_record/set', 0), (f'{P}/codes/read', 0)])

    def _message(self, c, u, msg):
        p = msg.payload.decode()
        if msg.topic.endswith('record/set') and not msg.topic.endswith('auto_record/set'):
            self.on_record(p == 'ON')
        elif msg.topic.endswith('auto_record/set'):
            self.on_auto(p == 'ON')
        elif msg.topic.endswith('codes/read'):
            self.on_codes()

    def _cfg(self, comp, key, conf):
        conf.update({'unique_id': f'van_obd_{key}', 'object_id': f'van_{key}', 'device': DEVICE})
        self.c.publish(f'homeassistant/{comp}/van_obd/{key}/config', json.dumps(conf), retain=True)

    def _discovery(self):
        status = {'topic': f'{P}/status'}
        conn = {'topic': f'{P}/connected', 'payload_available': 'ON', 'payload_not_available': 'OFF'}
        for group, avail in ((LIVE, [status, conn]), (KEEP, [status])):
            for key, name, unit, dc, icon, dp in group:
                conf = {'name': name, 'state_topic': f'{P}/{"live" if group is LIVE else "keep"}', 'icon': icon,
                        'value_template': "{{ value_json.%s if '%s' in value_json else None }}" % (key, key),
                        'availability': avail, 'availability_mode': 'all'}
                if key == 'regen':
                    conf['value_template'] = "{{ ('Active' if value_json.regen else 'No') if 'regen' in value_json else None }}"
                else:
                    conf.update({'state_class': 'total_increasing' if key == 'odo_mi' else 'measurement', 'suggested_display_precision': dp})
                    if unit:
                        conf['unit_of_measurement'] = unit
                    if dc:
                        conf['device_class'] = dc
                self._cfg('sensor', key, conf)
        self._cfg('binary_sensor', 'connected', {'name': 'Connected', 'state_topic': f'{P}/connected', 'device_class': 'connectivity',
                                                  'availability_topic': f'{P}/status', 'icon': 'mdi:car-connected'})
        self._cfg('switch', 'record', {'name': 'Record trip', 'command_topic': f'{P}/record/set', 'state_topic': f'{P}/record/state',
                                       'availability_topic': f'{P}/status', 'icon': 'mdi:record-rec'})
        self._cfg('switch', 'auto_record', {'name': 'Auto-record every drive', 'command_topic': f'{P}/auto_record/set',
                                            'state_topic': f'{P}/auto_record/state', 'availability_topic': f'{P}/status',
                                            'icon': 'mdi:record-circle-outline', 'entity_category': 'config'})
        self._cfg('button', 'read_codes', {'name': 'Read fault codes', 'command_topic': f'{P}/codes/read',
                                           'availability': [status, conn], 'availability_mode': 'all', 'icon': 'mdi:engine-off-outline'})
        self._cfg('sensor', 'fault_codes', {'name': 'Fault codes', 'state_topic': f'{P}/codes', 'value_template': '{{ value_json.count }}',
                                            'json_attributes_topic': f'{P}/codes', 'availability_topic': f'{P}/status', 'icon': 'mdi:alert-circle-outline',
                                            'state_class': 'measurement'})
        self._cfg('sensor', 'last_trip', {'name': 'Last trip', 'state_topic': f'{P}/last_trip', 'value_template': '{{ value_json.headline }}',
                                          'json_attributes_topic': f'{P}/last_trip', 'availability_topic': f'{P}/status', 'icon': 'mdi:map-marker-path'})
        self._cfg('sensor', 'trip_status', {'name': 'Trip', 'state_topic': f'{P}/trip', 'value_template': '{{ value_json.text }}',
                                            'json_attributes_topic': f'{P}/trip', 'availability_topic': f'{P}/status', 'icon': 'mdi:timer-outline'})
        for t, v in self.last.items():   # re-send the latest values after a reconnect
            self.c.publish(t, v, retain=True)

    def pub(self, topic, value, retain=True):
        v = value if isinstance(value, str) else json.dumps(value)
        self.last[f'{P}/{topic}'] = v
        self.c.publish(f'{P}/{topic}', v, retain=retain)

    def close(self):
        self.c.publish(f'{P}/status', 'offline', retain=True)
        self.c.loop_stop()
