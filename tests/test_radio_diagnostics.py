# SPDX-License-Identifier: GPL-3.0-only
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import support  # noqa: F401
from radio_diagnostics import MeshCoreInboxLog, MeshCoreInboxReader, RadioDiagnostics, meshcore_packet, meshtastic_packet


CORE = ("meshcore", "usb", "COM4")
MESH = ("meshtastic", "ble", "AA:BB:CC:DD:EE:FF")
START = 1_700_000_000_000


class MeshCoreInboxLogTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / "meshcore-inbox.jsonl"
        self.log = MeshCoreInboxLog(self.path)
        self.addCleanup(self.log.close)

    def rows(self):
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines()]

    def test_reader_logs_metadata_and_passes_original_frame_to_sdk(self):
        handle_rx = AsyncMock()
        reader = MeshCoreInboxReader(SimpleNamespace(handle_rx=handle_rx), self.log, CORE)
        message = "private test text"
        peer_key = "abcdef123456"
        frame = bytearray([16]) + bytearray((peer_key + message).encode())
        original = bytes(frame)
        with self.log.checking(CORE, "background"):
            asyncio.run(reader.handle_rx(frame))
            self.log.reply(CORE, {"event": "contact_message", "data": {"text": message, "pubkey_prefix": peer_key}})
            self.log.record(CORE, "journal", outcome="saved")

        handle_rx.assert_awaited_once()
        self.assertIs(handle_rx.await_args.args[0], frame)
        self.assertEqual(frame, original)
        started, transport, decoded, journal = self.rows()
        self.assertIsInstance(started["check"], int)
        self.assertEqual([row["check"] for row in (transport, decoded, journal)], [started["check"]] * 3)
        self.assertEqual([(row["radio"], row["source"]) for row in self.rows()], [(":".join(CORE), "background")] * 4)
        self.assertEqual((transport["stage"], transport["kind"], transport["code"], transport["size"]),
                         ("transport_frame", "contact_message", 16, len(frame)))
        self.assertEqual((decoded["stage"], decoded["event"]), ("sdk_reply", "contact_message"))
        self.assertEqual((journal["stage"], journal["outcome"]), ("journal", "saved"))
        contents = self.path.read_text(encoding="utf-8")
        self.assertNotIn(message, contents)
        self.assertNotIn(peer_key, contents)

    def test_late_frame_is_not_assigned_to_finished_or_other_radios_check(self):
        second_radio = ("meshcore", "ble", "AA:BB:CC:DD:EE:FF")
        with self.assertRaisesRegex(RuntimeError, "cancel check"), self.log.checking(CORE, "background"):
            self.log.frame(CORE, b"\x0a")
            raise RuntimeError("cancel check")

        with self.log.checking(second_radio, "manual"):
            self.log.frame(CORE, b"\x10")
            self.log.frame(second_radio, b"\x0a")

        first, empty, second, late, empty_second = self.rows()
        self.assertEqual(empty["check"], first["check"])
        self.assertEqual(empty_second["check"], second["check"])
        self.assertNotEqual(first["check"], second["check"])
        self.assertEqual((late["kind"], late["check"], late["source"]), ("contact_message", None, None))

    def test_errors_only_keep_known_reason_and_numeric_fields(self):
        with self.log.checking(CORE, "background"):
            self.log.frame(CORE, b"\x88 unrelated RF data")
            self.log.frame(CORE, b"\x01\x02")
            self.log.reply(CORE, {"event": "command_error", "data": {
                "reason": "parse_error", "packet_type": 16, "error_code": "arbitrary error text",
            }})
            self.log.reply(CORE, {"event": "command_error", "data": {
                "reason": "raw radio details", "error": "arbitrary error text", "error_code": 2,
            }})

        started, transport, parser, other = self.rows()
        self.assertEqual(started["stage"], "check_started")
        self.assertEqual(transport["kind"], "radio_error")
        self.assertEqual((parser["reason"], parser["packet_type"]), ("parse_error", 16))
        self.assertNotIn("error_code", parser)
        self.assertEqual((other["reason"], other["error_code"]), ("command_error", 2))
        contents = self.path.read_text(encoding="utf-8")
        for private in ("unrelated RF data", "arbitrary error text", "raw radio details"):
            self.assertNotIn(private, contents)

    def test_log_rotation_limits_backups(self):
        self.log.handler.maxBytes = 512
        for _ in range(20):
            with self.log.checking(CORE, "background"):
                self.log.frame(CORE, b"\x0a")

        files = sorted(self.path.parent.glob("meshcore-inbox.jsonl*"))
        self.assertEqual([file.name for file in files], ["meshcore-inbox.jsonl", "meshcore-inbox.jsonl.1", "meshcore-inbox.jsonl.2"])
        self.assertTrue(all(0 < file.stat().st_size < 512 for file in files))


class RadioDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.diagnostics = RadioDiagnostics()

    def test_meshcore_packet_includes_only_measured_packet_metadata(self):
        packet = meshcore_packet({
            "rssi": -93, "snr": 0, "payload_length": 107, "payload_type": 4, "route_type": 1,
            "path_len": 2, "adv_key": "12" * 32, "adv_lat": 31, "adv_lon": -98,
            "payload": "deadbeef", "message": "private", "signature": "some signature",
        })
        self.assertEqual(packet, {"type": "Advert", "route": "Flood", "hops": 2, "bytes": 107,
                                  "rssi": -93, "snr": 0, "from": "121212121212"})

    def test_meshcore_unknown_frame_does_not_turn_missing_path_into_zero_hops(self):
        packet = meshcore_packet({"rssi": -98, "route_type": -1, "payload_type": -1, "path_len": 0})
        self.assertEqual(packet, {"type": "Unknown", "rssi": -98})

    def test_meshtastic_excludes_non_rf_and_does_not_save_decoded_content(self):
        packet = {"from": 0xabcd, "to": 0xffffffff, "rxRssi": -88, "rxSnr": -5.25,
                  "hopStart": 4, "hopLimit": 2, "transportMechanism": "TRANSPORT_LORA_ALT1",
                  "decoded": {"portnum": "TEXT_MESSAGE_APP", "payload": b"private", "text": "private"}}
        self.assertEqual(meshtastic_packet(packet), {"type": "Text Message", "from": "!0000abcd",
                         "to": "Broadcast", "rssi": -88, "snr": -5.25, "bytes": 7, "hops": 2,
                         "route": "LoRa Alt 1"})
        self.assertIsNone(meshtastic_packet({**packet, "viaMqtt": True}))
        self.assertIsNone(meshtastic_packet({**packet, "transportMechanism": "TRANSPORT_API"}))

    def test_meshcore_airtime_uses_counter_deltas_and_rebaselines_on_reset(self):
        before = {"noise_floor": -113, "tx_air_secs": 40, "rx_air_secs": 5, "uptime_secs": 60}
        active = {"noise_floor": -112, "tx_air_secs": 41, "rx_air_secs": 7, "uptime_secs": 65}
        reset = {"noise_floor": -116, "tx_air_secs": 1, "rx_air_secs": 1, "uptime_secs": 2}
        for offset, stats in [(0, before), (5000, active), (10000, reset)]:
            self.diagnostics.record_sample(CORE, "meshcore", stats, now=START + offset)
        self.assertEqual(self.diagnostics.snapshot(CORE, now=START + 10000)["samples"], [
            {"time": START, "noise_floor": -113},
            {"time": START + 5000, "noise_floor": -112, "tx_airtime": 20.0, "rx_airtime": 40.0},
            {"time": START + 10000, "noise_floor": -116},
        ])

    def test_meshtastic_keeps_reported_zero_and_absent_values_distinct(self):
        self.diagnostics.record_sample(MESH, "meshtastic", {"tx_air_utilization": 0,
                                       "channel_utilization": 42.5}, now=START)
        self.diagnostics.record_sample(MESH, "meshtastic", {"tx_air_utilization": float("nan"),
                                       "channel_utilization": 101}, now=START + 5000)
        self.assertEqual(self.diagnostics.snapshot(MESH, now=START + 5000)["samples"], [
            {"time": START, "tx_airtime": 0, "channel_use": 42.5},
        ])
        self.assertFalse(self.diagnostics.sample_due(MESH, now=START + 5001))
        self.assertTrue(self.diagnostics.sample_due(MESH, now=START + 10000))

    def test_packet_log_is_per_radio_bounded_and_newest_first(self):
        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(lambda _: self.diagnostics.record_packet(CORE, {"type": "Advert"}, now=START),
                             range(800)))
        self.diagnostics.record_packet(CORE, {"type": "Text", "payload": "private"}, now=START + 5000)
        self.diagnostics.record_packet(MESH, {"type": "Telemetry"}, now=START + 5000)
        rows = self.diagnostics.snapshot(CORE, now=START + 5000)["packets"]
        self.assertEqual(len(rows), 600)
        self.assertEqual(rows[0], {"type": "Text", "time": START + 5000})
        self.assertEqual(len(self.diagnostics.snapshot(MESH, now=START + 5000)["packets"]), 1)
        self.assertEqual(self.diagnostics.snapshot(CORE, now=START + 1000000)["packets"], [])
        self.diagnostics.forget(MESH)
        self.assertEqual(self.diagnostics.snapshot(MESH, now=START + 5000)["packets"], [])
