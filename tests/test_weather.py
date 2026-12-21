# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import support  # noqa: F401
import bridge
from dashboard_store import DashboardStore
from meshcore.events import Event, EventType
from meshcore.parsing import lpp_parse_readings
from meshtastic.protobuf import telemetry_pb2
from google.protobuf.json_format import MessageToDict
from radio_weather import meshcore_weather_report, meshtastic_weather_report

NOW = 1797250000
MC = 'ab' * 32
MT = 'meshtastic:!12345678'


def packet(**metrics):
    return {'from': 0x12345678, 'id': 1, 'decoded': {'portnum': 'TELEMETRY_APP',
            'telemetry': {'time': NOW, 'environmentMetrics': metrics}}}


class WeatherTest(TestCase):
    def test_meshtastic_environment_fields_and_zero(self):
        report = meshtastic_weather_report(packet(temperature=0, relativeHumidity=98, barometricPressure=1001,
            windSpeed=2.5, windDirection=180, windGust=4.5, rainfall1h=0, rainfall24h=3), NOW)
        self.assertEqual(report['id'], MT)
        self.assertEqual(report['metrics'], {'temperature_c': 0, 'humidity_percent': 98, 'pressure_hpa': 1001,
            'wind_mps': 2.5, 'wind_direction_deg': 180, 'wind_gust_mps': 4.5, 'rain_1h_mm': 0, 'rain_24h_mm': 3})
        self.assertIsNone(meshtastic_weather_report({**packet(temperature=22), 'viaMqtt': True}, NOW))
        self.assertIsNone(meshtastic_weather_report(packet(temperature=float('nan'), relativeHumidity=101), NOW))

    def test_meshcore_lpp_environment_and_voltage(self):
        report = meshcore_weather_report(MC, {'lpp': [{'type': 'temperature', 'channel': 1, 'value': -4.2},
            {'type': 'humidity', 'channel': 2, 'value': 0}, {'type': 'barometer', 'channel': 3, 'value': 1002},
            {'type': 'voltage', 'channel': 1, 'value': 3.9}]}, NOW, 'Hill')
        self.assertEqual(report['id'], 'meshcore:' + MC)
        self.assertEqual(report['metrics'], {'temperature_c': -4.2, 'humidity_percent': 0, 'pressure_hpa': 1002,
                                             'battery_v': 3.9})
        self.assertIsNone(meshcore_weather_report('abcd', {'lpp': []}, NOW))

    def test_history_survives_reopen_deduplicates_and_merges_device_battery(self):
        with TemporaryDirectory() as directory, patch('dashboard_store.time.time', return_value=NOW):
            store = DashboardStore(Path(directory) / 'dashboard.sqlite3')
            first = meshtastic_weather_report(packet(temperature=3), NOW)
            store.record_weather(first)
            store.record_weather(first)
            battery = {'from': 0x12345678, 'id': 2, 'decoded': {'portnum': 'TELEMETRY_APP',
                'telemetry': {'deviceMetrics': {'batteryLevel': 0, 'voltage': 3.4}}}}
            store.record_weather(meshtastic_weather_report(battery, NOW + 1))
            row, = DashboardStore(store.path).weather_snapshot(720)['nodes']
            self.assertEqual(row['id'], MT)
            self.assertEqual(len(row['history']), 2)
            self.assertEqual(row['latest']['temperature_c']['value'], 3)
            self.assertEqual(row['latest']['battery_percent']['value'], 0)
            self.assertEqual(row['last_reading'], NOW)
            self.assertEqual(row['last_heard'], NOW + 1)

    def test_battery_only_node_not_discovered(self):
        with TemporaryDirectory() as directory:
            store = DashboardStore(Path(directory) / 'dashboard.sqlite3')
            store.record_weather({'id': MT, 'timestamp': NOW, 'received_at': NOW,
                                  'report_id': 'battery', 'metrics': {'battery_percent': 50}})
            self.assertEqual(store.weather_snapshot()['nodes'], [])

    def test_meshcore_weather_extension_after_unknown_sdk_type(self):
        # SAR-compatible extensions: speed and gust in hundredths of m/s, rain in tenths of mm.
        payload = {'lpp': [{'channel': 1, 'type': 'voltage', 'value': 4.2}],
                   'lpp_undecoded': '028100fa02890190028b000f028400b4036700d2'}
        report = meshcore_weather_report(MC, payload, NOW)
        self.assertEqual(report['metrics'], {'battery_v': 4.2, 'wind_mps': 2.5, 'wind_gust_mps': 4.0,
                                              'rain_mm': 1.5, 'wind_direction_deg': 180, 'temperature_c': 21.0})

    def test_duplicate_without_sensor_clock_does_not_move_weather_time(self):
        with TemporaryDirectory() as directory, patch('dashboard_store.time.time', return_value=NOW):
            store = DashboardStore(Path(directory) / 'dashboard.sqlite3')
            message = packet(temperature=4)
            del message['decoded']['telemetry']['time']
            store.record_weather(meshtastic_weather_report(message, NOW))
            store.record_weather(meshtastic_weather_report(message, NOW + 90))
            node, = store.weather_snapshot()['nodes']
            self.assertEqual(node['last_reading'], NOW)
            self.assertEqual(node['last_heard'], NOW + 90)
            self.assertEqual(node['latest']['temperature_c']['timestamp'], NOW)
            self.assertEqual(len(node['history']), 1)


class WeatherBridgeTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.store = DashboardStore(Path(self.directory) / 'dashboard.sqlite3')
        self.enterContext(patch.object(bridge, 'dashboard', self.store))
        self.enterContext(patch.object(bridge, 'time', return_value=NOW))
        self.enterContext(patch('dashboard_store.time.time', return_value=NOW))
        self.enterContext(patch.object(bridge, 'radios', {}))
        self.enterContext(patch.object(bridge, 'locks', {}))
        self.enterContext(patch.object(bridge, 'contact_rosters', {}))
        self.enterContext(patch.object(bridge, 'connection_targets', {}))

    async def test_meshtastic_sdk_protobuf_received_by_bridge(self):
        telemetry = telemetry_pb2.Telemetry(time=NOW)
        telemetry.environment_metrics.temperature = 0
        telemetry.environment_metrics.wind_speed = 3.5
        telemetry.environment_metrics.rainfall_24h = 1.25
        key = ('meshtastic', 'usb', 'COM11')
        bridge.radios[key] = SimpleNamespace(interface=SimpleNamespace(nodesByNum={0x12345678: {'user': {'longName': 'Porch'}}}))
        bridge.record_meshtastic_weather(key, {'from': 0x12345678, 'id': 7, 'decoded': {
            'portnum': 'TELEMETRY_APP', 'telemetry': MessageToDict(telemetry)}})
        node, = self.store.weather_snapshot()['nodes']
        self.assertEqual(node['label'], 'Porch')
        self.assertEqual(node['latest']['temperature_c']['value'], 0)
        self.assertEqual(node['latest']['wind_mps']['value'], 3.5)
        self.assertEqual(node['latest']['rain_24h_mm']['value'], 1.25)

    async def test_meshcore_automatic_poll_captures_sdk_tail_and_names_sensor(self):
        key = ('meshcore', 'usb', 'COM12')
        contact = {'public_key': MC, 'type': 4, 'adv_name': 'Hill station'}
        roster = {MC: contact}
        callbacks = []
        def subscribe(kind, callback, attribute_filters=None):
            callbacks.append(callback)
            return callback
        def unsubscribe(callback):
            callbacks.remove(callback)
        raw = bytes.fromhex('01740190026700d2028100fa028b000f')
        readings, tail = lpp_parse_readings(raw)
        async def request(destination, timeout):
            self.assertTrue(bridge.locks[key[1:]].locked())
            self.assertEqual(destination, bytes.fromhex(MC))
            for callback in callbacks[:]:
                callback(Event(EventType.TELEMETRY_RESPONSE, {'tag': '01234567', 'lpp': readings,
                    'lpp_undecoded': tail.hex(), 'pubkey_prefix': MC[:12]}))
            return readings
        commands = SimpleNamespace(get_contacts=AsyncMock(return_value=Event(EventType.CONTACTS, roster)),
                                   req_telemetry_sync=AsyncMock(side_effect=request))
        bridge.radios[key] = SimpleNamespace(commands=commands, is_connected=True, contacts=roster,
            subscribe=subscribe, unsubscribe=unsubscribe)
        await bridge.poll_meshcore_weather(key)
        node, = self.store.weather_snapshot()['nodes']
        self.assertEqual(node['label'], 'Hill station')
        self.assertEqual(node['latest']['wind_mps']['value'], 2.5)
        self.assertEqual(node['latest']['rain_mm']['value'], 1.5)
        self.assertEqual(node['latest']['battery_v']['value'], 4.0)
        self.assertEqual(callbacks, [])
        self.assertFalse(bridge.locks[key[1:]].locked())

    async def test_meshcore_push_rejects_ambiguous_prefix(self):
        key = ('meshcore', 'usb', 'COM12')
        payload = {'tag': 'aaaa0000', 'timestamp': NOW, 'pubkey_prefix': MC[:12],
                   'lpp': [{'channel': 2, 'type': 'humidity', 'value': 50}]}
        node = SimpleNamespace(contacts={MC: {'adv_name': 'Hill'}, MC[:12]+'cd'*26: {'adv_name': 'Other'}})
        await bridge.record_meshcore_weather_event(key, node, payload)
        self.assertEqual(self.store.weather_snapshot()['nodes'], [])
        del node.contacts[MC[:12]+'cd'*26]
        await bridge.record_meshcore_weather_event(key, node, payload)
        row, = self.store.weather_snapshot()['nodes']
        self.assertEqual(row['latest']['humidity_percent']['value'], 50)
