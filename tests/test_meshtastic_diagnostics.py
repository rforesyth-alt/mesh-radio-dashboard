# SPDX-License-Identifier: GPL-3.0-only
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import support  # noqa: F401
from meshtastic import publishingThread
from meshtastic_radio import MeshtasticRadio
from pubsub import pub


LOCAL = 0x1234
REMOTE = 0xABCD


class PacketDiagnosticsTest(unittest.TestCase):
    def open_radio(self, on_packet, *, early=(), on_message=None):
        class Interface:
            def __init__(self, devPath, timeout):
                self.myInfo = None
                self.nodes = {}
                for packet in early:
                    pub.sendMessage("meshtastic.receive.position", packet=packet, interface=self)
                self.myInfo = SimpleNamespace(my_node_num=LOCAL)

            def close(self):
                pass

        with mock.patch("meshtastic.serial_interface.SerialInterface", Interface):
            return MeshtasticRadio("usb", "COM4", on_message, on_packet=on_packet)

    def test_callback_records_only_remote_lora_packets_from_its_own_interface(self):
        first_packets, second_packets = [], []
        first = self.open_radio(first_packets.append)
        second = self.open_radio(second_packets.append)
        self.addCleanup(second.close)
        lora = {"from": REMOTE, "rxRssi": -91, "rxSnr": -3}
        unmeasured_lora = {"from": REMOTE, "transportMechanism": "TRANSPORT_LORA_ALT1"}
        try:
            for packet in (lora, unmeasured_lora, {**lora, "viaMqtt": True}, {**lora, "from": LOCAL},
                           {**lora, "from": 0}, {**lora, "transportMechanism": "TRANSPORT_API"}):
                pub.sendMessage("meshtastic.receive.position", packet=packet, interface=first.interface)
            self.assertEqual(first_packets, [lora, unmeasured_lora])
            self.assertEqual(first._last_packet_signal, (-91, -3))
            self.assertEqual(second_packets, [])
        finally:
            first.close()
        pub.sendMessage("meshtastic.receive.position", packet=lora, interface=first.interface)
        self.assertEqual(first_packets, [lora, unmeasured_lora])

    def test_packet_received_before_local_identity_is_checked_after_setup(self):
        received = []
        remote = {"from": REMOTE, "rxRssi": -90}
        own = {"from": LOCAL, "rxRssi": -58}
        radio = self.open_radio(received.append, early=[remote, own])
        self.addCleanup(radio.close)
        drained = threading.Event()
        publishingThread.queueWork(drained.set)
        self.assertTrue(drained.wait(2))
        self.assertEqual(received, [remote])
        self.assertEqual(radio._last_packet_signal, (-90, None))

    def test_callback_failure_keeps_receive_and_signal_available(self):
        def fail(packet):
            raise ValueError("private message content")

        saved = []
        radio = self.open_radio(fail, on_message=lambda message: saved.append(message) or message)
        self.addCleanup(radio.close)
        packet = {"from": REMOTE, "to": LOCAL, "rxRssi": -85, "decoded": {"text": "keep this text"}}
        with self.assertLogs("meshtastic_radio", "WARNING") as logs:
            pub.sendMessage("meshtastic.receive.text", packet=packet, interface=radio.interface)
        self.assertNotIn("private message content", "".join(logs.output))
        self.assertEqual(radio._last_packet_signal, (-85, None))
        self.assertEqual([message["data"]["text"] for message in saved], ["keep this text"])
