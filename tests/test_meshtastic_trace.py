# SPDX-License-Identifier: GPL-3.0-only
from threading import Event
from types import SimpleNamespace
from unittest import TestCase, mock

import support  # noqa: F401
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import mesh_pb2, portnums_pb2

from meshtastic_trace import trace_meshtastic


LOCAL = 0x1234
DESTINATION = 0x5678


class SimulatedInterface(MeshInterface):
    """Use the SDK's packet decoder and response dispatcher without a radio."""

    def __init__(self):
        super().__init__()
        self.myInfo = mesh_pb2.MyNodeInfo(my_node_num=LOCAL)
        self.isConnected.set()
        self.localNode.localConfig.lora.hop_limit = 3
        self.nodesByNum = {DESTINATION: {"user": {"longName": "Far radio"}}}
        self.writes = []
        self.respond = lambda request_id: None

    def _sendToRadioImpl(self, frame):
        self.writes.append(frame.packet)
        self.respond(frame.packet.id)

    def reply(self, request_id, route=None, *, sender=DESTINATION, recipient=LOCAL, routing=None, relays=None):
        if routing is None:
            payload = route.SerializeToString()
            port = portnums_pb2.PortNum.TRACEROUTE_APP
        else:
            payload = mesh_pb2.Routing(error_reason=routing).SerializeToString()
            port = portnums_pb2.PortNum.ROUTING_APP
        if relays is None:
            relays = len(route.route_back) if route is not None else 0
        packet = mesh_pb2.MeshPacket(to=recipient, hop_start=3, hop_limit=3 - relays)
        setattr(packet, "from", sender)
        packet.decoded.CopyFrom(mesh_pb2.Data(portnum=port, request_id=request_id, payload=payload))
        self._handlePacketFromRadio(packet)


class MeshtasticTraceTest(TestCase):
    def setUp(self):
        self.interface = SimulatedInterface()
        self.device = SimpleNamespace(interface=self.interface, is_connected=True, transport="ble")

    def trace(self, **kwargs):
        return trace_meshtastic(self.device, "!00005678", **kwargs)

    def test_correlated_reply_preserves_wire_order_and_per_hop_snr(self):
        route = mesh_pb2.RouteDiscovery(route=[0xABCD, 0xFFFFFFFF], snr_towards=[12, -128, -14],
                                        route_back=[0x8765, 0xBCDE], snr_back=[0, -11, 21])

        def respond(request_id):
            self.interface.reply(request_id + 1, route)
            self.interface.reply(request_id, route, sender=0x1111)
            self.interface.reply(request_id, route, recipient=0x1111)
            self.interface.reply(request_id, route)

        self.interface.respond = respond
        outbound, inbound = self.trace()
        self.assertEqual(outbound, [
            {"id": "!0000abcd", "label": "!0000abcd", "snr": 3.0},
            {"id": None, "label": "Unknown relay", "snr": None},
            {"id": "!00005678", "label": "Far radio", "snr": -3.5},
        ])
        self.assertEqual(inbound, [
            {"id": "!00008765", "label": "!00008765", "snr": 0.0},
            {"id": "!0000bcde", "label": "!0000bcde", "snr": -2.75},
            {"id": "self", "label": "Local radio", "snr": 5.25},
        ])
        request, = self.interface.writes
        self.assertEqual((request.to, request.hop_limit), (DESTINATION, 3))
        self.assertEqual(request.decoded.portnum, portnums_pb2.PortNum.TRACEROUTE_APP)
        self.assertTrue(request.decoded.want_response)
        self.assertFalse(request.pki_encrypted)
        self.assertEqual(self.interface.responseHandlers, {})

    def test_legacy_reply_has_no_invented_return_path_or_snr(self):
        route = mesh_pb2.RouteDiscovery(route=[0x12345678])
        self.interface.respond = lambda request_id: self.interface.reply(request_id, route)
        outbound, inbound = self.trace()
        self.assertEqual([(hop["id"], hop["snr"]) for hop in outbound],
                         [("!12345678", None), ("!00005678", None)])
        self.assertEqual(inbound, [])

    def test_direct_reply_uses_the_destination_and_local_snr(self):
        route = mesh_pb2.RouteDiscovery(snr_towards=[0], snr_back=[-9])
        self.interface.respond = lambda request_id: self.interface.reply(request_id, route)
        outbound, inbound = self.trace()
        self.assertEqual(outbound, [{"id": "!00005678", "label": "Far radio", "snr": 0.0}])
        self.assertEqual(inbound, [{"id": "self", "label": "Local radio", "snr": -2.25}])

    def test_incomplete_return_metadata_does_not_claim_a_direct_path(self):
        route = mesh_pb2.RouteDiscovery(snr_towards=[0], snr_back=[-9])
        self.interface.respond = lambda request_id: self.interface.reply(request_id, route, relays=1)
        outbound, inbound = self.trace()
        self.assertEqual(outbound, [{"id": "!00005678", "label": "Far radio", "snr": 0.0}])
        self.assertEqual(inbound, [])

    def test_cancel_and_timeout_remove_the_pending_dispatcher(self):
        cancelled = Event()
        self.interface.respond = lambda _: cancelled.set()
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.trace(cancel=cancelled)
        self.assertEqual(self.interface.responseHandlers, {})

        self.interface.respond = lambda _: None
        with mock.patch("meshtastic_trace.TRACE_TIMEOUT", 0.01):
            with self.assertRaisesRegex(RuntimeError, "did not reply"):
                self.trace()
        self.assertEqual(self.interface.responseHandlers, {})

    def test_routing_failure_reports_the_reason_without_a_path(self):
        self.interface.respond = lambda request_id: self.interface.reply(
            request_id, sender=LOCAL, routing=mesh_pb2.Routing.NO_CHANNEL)
        with self.assertRaisesRegex(RuntimeError, "NO_CHANNEL"):
            self.trace()
        self.assertEqual(self.interface.responseHandlers, {})

    def test_busy_radio_fails_without_writing_or_registering_a_response(self):
        self.interface.queueStatus = mesh_pb2.QueueStatus(free=0, maxlen=10)
        with self.assertRaisesRegex(RuntimeError, "send queue is full"):
            self.trace()
        self.assertEqual(self.interface.writes, [])
        self.assertEqual(self.interface.responseHandlers, {})

    def test_usb_sends_one_complete_frame_without_flushing(self):
        writes = []

        def write(raw):
            writes.append(raw)
            header = b"\x94\xc3" + (len(raw) - 4).to_bytes(2, "big")
            self.assertEqual(raw[:4], header)
            request = mesh_pb2.ToRadio.FromString(raw[4:]).packet
            route = mesh_pb2.RouteDiscovery(snr_towards=[0])
            self.interface.reply(request.id, route)
            return len(raw)

        self.device.transport = "usb"
        self.interface.stream = SimpleNamespace(write=write)
        outbound, _ = self.trace()
        self.assertEqual(outbound, [{"id": "!00005678", "label": "Far radio", "snr": 0.0}])
        self.assertEqual(len(writes), 1)
