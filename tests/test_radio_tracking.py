# SPDX-License-Identifier: GPL-3.0-only
from struct import pack
import unittest
from unittest.mock import AsyncMock

import support  # noqa: F401
from Crypto.Signature import eddsa
from google.protobuf.json_format import MessageToDict
from meshcore.events import EventDispatcher, EventType
from meshcore.packets import PacketType
from meshcore.reader import MessageReader
from meshtastic.protobuf.mesh_pb2 import Position

from meshcore_contacts import parse_contact
from radio_tracking import meshcore_position_report, meshtastic_position_report, meshtastic_tracker_id


NOW = 1_800_000_000
IDENTITY = eddsa.import_private_key(bytes(range(32)))
PUBLIC_KEY = IDENTITY.public_key().export_key(format="raw").hex()


def position_packet(position=None, **fields):
    return {"from": 0xabcd, "id": 7601, "decoded": {"portnum": "POSITION_APP", "position": (
        {"latitudeI": 295000000, "longitudeI": -985000000} if position is None else position
    )}, **fields}


def advert(app_data, *, time=NOW - 120, prefix=b"\x11\x00"):
    identity_header = bytes.fromhex(PUBLIC_KEY) + pack("<I", time)
    signature = eddsa.new(IDENTITY, "rfc8032").sign(identity_header + app_data)
    return prefix + identity_header + signature + app_data


class RadioTrackingTest(unittest.TestCase):
    def test_meshtastic_keeps_reported_fix_time_and_precision(self):
        position = {"latitudeI": 295000000, "longitudeI": -985000000, "timestamp": NOW - 123,
                    "time": NOW - 10, "precisionBits": 15, "altitude": 0, "groundSpeed": 18}
        tracker_id, point = meshtastic_position_report(position_packet(position), NOW)
        self.assertEqual(tracker_id, "meshtastic:!0000abcd")
        self.assertEqual((point["lat"], point["lon"]), (29.5, -98.5))
        self.assertEqual(point["timestamp"], NOW - 123)
        self.assertEqual(point["received_at"], NOW)
        self.assertTrue(point["fix_time_known"])
        self.assertEqual(point["altitude_m"], 0)
        self.assertEqual(point["speed_mps"], 5)
        self.assertEqual(point["accuracy_m"], 730)
        self.assertEqual(point["source"], "meshtastic_position")

    def test_meshtastic_excludes_non_lora_and_coordinate_free_packets(self):
        self.assertIsNone(meshtastic_position_report(position_packet(viaMqtt=True), NOW))
        self.assertIsNone(meshtastic_position_report(position_packet(transportMechanism="TRANSPORT_MQTT"), NOW))
        for position in ({}, {"latitudeI": 700}, {"latitudeI": 0, "longitudeI": 0},
                         {"latitudeI": 500, "longitudeI": 700, "precisionBits": 0},
                         {"latitudeI": 999999999, "longitudeI": 700}):
            with self.subTest(position=position):
                self.assertIsNone(meshtastic_position_report(position_packet(position), NOW))
        ordinary = {"from": 0xabcd, "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "hello"}}
        self.assertIsNone(meshtastic_position_report(ordinary, NOW))
        self.assertEqual(meshtastic_tracker_id(ordinary), "meshtastic:!0000abcd")

    def test_meshtastic_deduplicates_across_receivers_without_using_reception_time(self):
        packet = position_packet({"latitudeI": 295000000, "longitudeI": -985000000, "timestamp": NOW + 99999})
        _, first = meshtastic_position_report(packet, NOW)
        _, second = meshtastic_position_report(packet, NOW + 7)
        self.assertEqual(first["report_id"], second["report_id"])
        self.assertEqual(first["timestamp"], NOW)
        self.assertFalse(first["fix_time_known"])
        packet["id"] += 1
        self.assertNotEqual(meshtastic_position_report(packet, NOW)[1]["report_id"], first["report_id"])

    def test_meshtastic_decodes_protobuf_on_zero_latitude_with_signed_longitude(self):
        position = MessageToDict(Position(latitude_i=0, longitude_i=-985000000, precision_bits=15))
        self.assertEqual(position["latitudeI"], 0)
        self.assertEqual(meshtastic_position_report(position_packet(position), NOW)[1]["lon"], -98.5)

    def test_retransmitted_meshtastic_fix_is_the_same_report(self):
        packet = position_packet({"latitudeI": 295000000, "longitudeI": -985000000, "timestamp": NOW - 10})
        first = meshtastic_position_report(packet, NOW)[1]
        packet["id"] += 1
        self.assertEqual(meshtastic_position_report(packet, NOW + 1)[1]["report_id"], first["report_id"])

    def test_meshcore_decodes_a_signed_export_and_deduplicates_routes(self):
        app = b"\x94" + pack("<ii", 29500000, -98500000) + b"Trail tracker"
        first = meshcore_position_report("meshcore://" + advert(app).hex(), PUBLIC_KEY, NOW)
        scoped = b"\x10\x22\x11\x44\x33\x41\x12\x34"
        second = meshcore_position_report(advert(app, prefix=scoped), PUBLIC_KEY.upper(), NOW + 2)
        tracker_id, point = first
        self.assertEqual(tracker_id, "meshcore:" + PUBLIC_KEY)
        self.assertEqual(point["report_id"], second[1]["report_id"])
        self.assertEqual((point["lat"], point["lon"]), (29.5, -98.5))
        self.assertEqual(point["timestamp"], NOW - 120)
        self.assertEqual(point["source"], "meshcore_advert")
        # A timestamp for the advert is separate from a sensor's GPS fix time.
        self.assertFalse(point["fix_time_known"])

    def test_meshcore_ignores_tampering_wrong_key_and_truncation(self):
        app = b"\x14" + pack("<ii", 0, 29500000)
        raw = advert(app)
        self.assertEqual(meshcore_position_report(raw, PUBLIC_KEY, NOW)[1]["lat"], 0)
        for invalid in (advert(b"\x14\x00"), raw[:-1] + b"\x00", raw[:-1], b"",
                        advert(b"\x24\x01")):
            self.assertIsNone(meshcore_position_report(invalid, PUBLIC_KEY, NOW))
        self.assertIsNone(meshcore_position_report(raw, "f" * 64, NOW))
        self.assertIsNone(meshcore_position_report(raw, None, NOW))

    def test_signed_advert_with_no_location_can_only_update_last_heard(self):
        for app in (b"\x84Trail tracker", b"\x14" + b"\x00" * 8):
            self.assertEqual(meshcore_position_report(advert(app), PUBLIC_KEY, NOW),
                             ("meshcore:" + PUBLIC_KEY, None))

    def test_meshcore_dm_import_still_rejects_sensor_cards(self):
        data = b"\x94" + pack("<ii", 29500000, -98500000) + b"Sensor"
        with self.assertRaisesRegex(ValueError, "companion contact"):
            parse_contact("meshcore://" + advert(data).hex())
        contact = parse_contact("meshcore://" + advert(b"\x81Test companion").hex())
        self.assertEqual((contact["public_key"], contact["adv_name"]), (PUBLIC_KEY, "Test companion"))


class MeshCoreTrackingFrameTest(unittest.IsolatedAsyncioTestCase):
    async def test_pinned_reader_delivers_the_raw_signed_payload_for_rx(self):
        dispatcher = EventDispatcher()
        dispatcher.dispatch = AsyncMock()
        reader = MessageReader(dispatcher)
        raw = advert(b"\x94" + pack("<ii", 29500000, -98500000) + b"Tracker")
        await reader.handle_rx(bytes((PacketType.LOG_DATA.value, 32, 180)) + raw)
        event = dispatcher.dispatch.await_args.args[0]
        self.assertEqual(event.type, EventType.RX_LOG_DATA)
        self.assertEqual(event.payload["adv_key"], PUBLIC_KEY)
        _, point = meshcore_position_report(event.payload["payload"], event.payload["adv_key"], NOW)
        self.assertEqual((point["lat"], point["lon"]), (29.5, -98.5))


class TrackerDiscoveryTest(unittest.TestCase):
    def test_live_candidates_merge_receivers_and_battery_without_recording_a_trail(self):
        from radio_tracking import TrackerDiscovery
        discovery = TrackerDiscovery()
        tracker, point = meshtastic_position_report(position_packet(), NOW)
        discovery.observe(tracker, 'meshtastic:usb:COM3', NOW, point=point, reason='Position report')
        discovery.observe(tracker, 'meshtastic:usb:COM4', NOW + 2, point=point, reason='Position report')
        discovery.observe(tracker, 'meshtastic:usb:COM3', NOW + 3, label='Hiker', battery_percent=72)
        row, = discovery.snapshot(NOW + 3)
        self.assertEqual(row['label'], 'Hiker')
        self.assertEqual(row['receivers'], ['meshtastic:usb:COM3', 'meshtastic:usb:COM4'])
        self.assertEqual(row['latest']['lat'], 29.5)
        self.assertEqual(row['battery_percent'], 72)
        self.assertEqual(row['last_heard'], NOW + 3)
        self.assertEqual(discovery.snapshot(NOW + 3, {tracker}), [])
        self.assertEqual(discovery.snapshot(NOW + 86404), [])

    def test_meshcore_discovery_uses_signed_identity_and_location(self):
        from radio_tracking import meshcore_tracker_observation
        raw = advert(b'\x94' + pack('<ii', 29500000, -98500000) + b'Trail tracker')
        tracker, point, role, name = meshcore_tracker_observation(raw, PUBLIC_KEY, NOW)
        self.assertEqual(tracker, 'meshcore:' + PUBLIC_KEY)
        self.assertEqual(role, 4)
        self.assertEqual(name, 'Trail tracker')
        self.assertEqual(point['lat'], 29.5)
        self.assertIsNone(meshcore_tracker_observation(raw[:-1] + b'X', PUBLIC_KEY, NOW))

    def test_radio_cache_cannot_replace_a_live_position(self):
        from radio_tracking import TrackerDiscovery
        discovery = TrackerDiscovery()
        tracker, point = meshtastic_position_report(position_packet(), NOW)
        discovery.observe(tracker, 'meshtastic:usb:COM3', NOW, point=point, reason='Position report')
        discovery.observe(tracker, 'meshtastic:usb:COM3', NOW + 60,
                          point={**point, 'source': 'cached', 'timestamp': NOW + 60}, reason='Known position', cached=True)
        row, = discovery.snapshot(NOW + 60)
        self.assertEqual(row['latest']['source'], 'meshtastic_position')
        self.assertEqual(row['latest']['timestamp'], NOW)
        self.assertFalse(row['cached'])

    def test_non_tracker_identity_without_position_is_retained_but_not_discovered(self):
        from radio_tracking import TrackerDiscovery
        discovery = TrackerDiscovery()
        tracker, point = meshtastic_position_report(position_packet(), NOW)
        discovery.observe(tracker, 'meshtastic:usb:COM3', NOW, role='Client')
        self.assertEqual(discovery.snapshot(NOW), [])
        discovery.observe(tracker, 'meshtastic:usb:COM4', NOW + 1, role='Tracker', role_cached=True,
                          point=point, reason='Position report')
        row, = discovery.snapshot(NOW + 1)
        self.assertEqual((row['role'], row['classification']), ('Client', 'other'))
        discovery.observe(tracker, 'meshtastic:usb:COM3', NOW + 2, role='Tracker', reason='Tracker role')
        row, = discovery.snapshot(NOW + 2)
        self.assertEqual(row['classification'], 'tracker')

    def test_discovery_limit_prioritizes_trackers_over_other_nodes(self):
        from radio_tracking import TrackerDiscovery
        discovery = TrackerDiscovery(limit=2)
        tracker, point = meshtastic_position_report(position_packet(), NOW)
        discovery.observe(tracker, 'meshtastic:usb:COM3', NOW, role='Tracker', reason='Tracker role')
        for i in range(3):
            discovery.observe(f'meshtastic:!{i:08x}', 'meshtastic:usb:COM3', NOW + i + 1,
                              role='Client', point=point, reason='Position report')
        self.assertIn(tracker, [row['id'] for row in discovery.snapshot(NOW + 3)])
