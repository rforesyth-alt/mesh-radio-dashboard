# SPDX-License-Identifier: GPL-3.0-only

import unittest
from unittest.mock import AsyncMock, patch

import support
from meshcore.commands import CommandHandler
from meshcore.events import Event, EventDispatcher, EventType
from meshcore.packets import CommandType, PacketType
from meshcore.reader import MessageReader

from meshcore_trace import meshcore_trace_targets, trace_meshcore


DESTINATION = "cc34" + "00" * 30
RELAY = "ab12" + "00" * 30
OTHER_RELAY = "ab12" + "ff" * 30


def contact(name, *, kind=2, count=0, mode=0, path=""):
    return {"adv_name": name, "type": kind, "out_path_len": count,
            "out_path_hash_mode": mode, "out_path": path}


class SimulatedCompanion:
    def __init__(self, contacts, *, reply=True, ack=True):
        self.dispatcher = EventDispatcher()
        self.reader = MessageReader(self.dispatcher)
        self.commands = CommandHandler()
        self.commands.set_dispatcher(self.dispatcher)
        self.commands.set_connection(self)
        self.commands.get_contacts = AsyncMock(return_value=Event(EventType.CONTACTS, contacts))
        self.subscribe = self.dispatcher.subscribe
        self.frames = []
        self.reply = reply
        self.ack = ack

    def unsubscribe(self, subscription):
        subscription.unsubscribe()

    async def send(self, frame):
        self.frames.append(bytes(frame))
        tag, auth, flags, path = frame[1:5], frame[5:9], frame[9], frame[10:]
        count = len(path) >> flags
        if self.reply:
            header = bytes((PacketType.TRACE_DATA.value, 0, len(path), flags))
            wrong_path = bytes([path[0] ^ 1]) + path[1:]
            # Trace notifications can arrive before the local send acknowledgement.
            await self.reader.handle_rx(header + tag + b"\x00" * 4 + path + bytes(count + 1))
            await self.reader.handle_rx(header + tag + auth + wrong_path + bytes(count + 1))
            snrs = bytes(((-8 + 5 * index) % 256 for index in range(count + 1)))
            await self.reader.handle_rx(header + tag + auth + path + snrs)
        ack_tag = tag if self.ack else bytes([tag[0] ^ 1]) + tag[1:]
        await self.reader.handle_rx(bytes((PacketType.MSG_SENT.value, 0)) + ack_tag + (3000).to_bytes(4, "little"))


class MeshCoreTraceTest(unittest.IsolatedAsyncioTestCase):
    async def simulated_companion(self, contacts, **options):
        radio = SimulatedCompanion(contacts, **options)
        await radio.dispatcher.start()
        self.addAsyncCleanup(radio.dispatcher.stop)
        return radio

    def test_targets_are_saved_repeaters_with_usable_routes(self):
        direct = "44" * 32
        contacts = {
            DESTINATION: contact("Remote", count=1, mode=1, path="ab12"),
            direct: contact("Direct"),
            RELAY: contact("Flood only", count=-1, mode=-1),
            OTHER_RELAY: contact("Three-byte route", count=1, mode=2, path="ff0000"),
            "47" * 32: contact("Companion", kind=1),
            "45" * 32: contact("Unusable route", count=2, path="bc"),
            "46" * 32: contact("Too many hops", count=32, path="fd" * 32),
        }
        self.assertEqual(meshcore_trace_targets(contacts), [
            {"id": direct, "label": "Direct"}, {"id": DESTINATION, "label": "Remote"},
        ])

    async def test_round_trip_preserves_direction_and_signed_snr(self):
        radio = await self.simulated_companion({
            DESTINATION: contact("Remote", count=2, mode=1, path="ab1200ed"),
            RELAY: contact("Relay", count=-1, mode=-1),
        })
        outbound, inbound = await trace_meshcore(radio, DESTINATION.upper(), direct_repeaters={DESTINATION})
        self.assertEqual(radio.frames[0][0], CommandType.SEND_TRACE_PATH.value)
        self.assertEqual(radio.frames[0][9:], bytes.fromhex("01ab1200edcc3400edab12"))
        self.assertEqual(outbound, [
            {"id": RELAY, "label": "Relay", "snr": -2.0},
            {"id": None, "label": "Unknown hash 00ED", "snr": -0.75},
            {"id": DESTINATION, "label": "Remote", "snr": 0.5},
        ])
        self.assertEqual(inbound, [
            {"id": None, "label": "Unknown hash 00ED", "snr": 1.75},
            {"id": RELAY, "label": "Relay", "snr": 3.0},
            {"id": "self", "label": "This radio", "snr": 4.25},
        ])
        self.assertEqual(radio.dispatcher.subscriptions, [])

    async def test_direct_measurement_has_no_extra_relay(self):
        for mode, encoded in ((0, b"\x00\xcc"), (2, b"\x01\xcc\x34")):
            with self.subTest(mode=mode):
                radio = await self.simulated_companion({DESTINATION: contact("Nearby", mode=mode)})
                outbound, inbound = await trace_meshcore(radio, DESTINATION)
                self.assertEqual(outbound, [{"id": DESTINATION, "label": "Nearby", "snr": -2.0}])
                self.assertEqual(inbound, [{"id": "self", "label": "This radio", "snr": -0.75}])
                self.assertEqual(radio.frames[0][9:], encoded)

    async def test_ambiguous_relay_has_no_public_key(self):
        radio = await self.simulated_companion({
            DESTINATION: contact("Remote", count=1, mode=1, path="ab12"),
            RELAY: contact("Relay"), OTHER_RELAY: contact("Another relay"),
        })
        outbound, inbound = await trace_meshcore(radio, DESTINATION)
        self.assertEqual(outbound[0], {"id": None, "label": "Ambiguous hash AB12", "snr": -2.0})
        self.assertIsNone(inbound[0]["id"])

    async def test_verified_direct_repeater_can_be_traced_without_a_saved_route(self):
        for length in (-1, None):
            with self.subTest(length=length):
                contacts = {
                    DESTINATION: contact("Nearby", count=length, mode=-1),
                    "cc99" + "ff" * 30: contact("Shares first byte", kind=1),
                }
                radio = await self.simulated_companion(contacts)
                self.assertEqual(meshcore_trace_targets(contacts, {DESTINATION.upper()}), [
                    {"id": DESTINATION, "label": "Nearby"},
                ])
                outbound, inbound = await trace_meshcore(radio, DESTINATION, direct_repeaters={DESTINATION})
                self.assertEqual(radio.frames[0][9:], b"\x01\xcc\x34")
                self.assertEqual(outbound, [{"id": DESTINATION, "label": "Nearby", "snr": -2.0}])
                self.assertEqual(inbound, [{"id": "self", "label": "This radio", "snr": -0.75}])
                self.assertEqual(contacts[DESTINATION]["out_path_len"], length)

    async def test_discovery_proof_requires_full_key_and_unique_prefix(self):
        contacts = {DESTINATION: contact("Nearby", count=-1, mode=-1)}
        radio = await self.simulated_companion(contacts)
        with self.assertRaisesRegex(ValueError, "learned route"):
            await trace_meshcore(radio, DESTINATION, direct_repeaters={DESTINATION[:16]})
        direct_repeaters = {DESTINATION, "cc34" + "ff" * 30}
        self.assertEqual(meshcore_trace_targets(contacts, direct_repeaters), [])
        with self.assertRaisesRegex(ValueError, "shares"):
            await trace_meshcore(radio, DESTINATION, direct_repeaters=direct_repeaters)
        self.assertEqual(radio.frames, [])

    async def test_recent_roster_revalidates_only_the_selected_repeater(self):
        cached = {DESTINATION: contact("Old name"), RELAY: contact("Saved relay")}
        radio = await self.simulated_companion(cached)
        saved = contact("Current name", count=1, mode=1, path="ab12")
        radio.commands.get_contact_by_key = AsyncMock(return_value=Event(
            EventType.NEXT_CONTACT, {"public_key": DESTINATION, **saved}))

        outbound, inbound = await trace_meshcore(radio, DESTINATION, contacts=cached)

        radio.commands.get_contact_by_key.assert_awaited_once_with(bytes.fromhex(DESTINATION))
        radio.commands.get_contacts.assert_not_awaited()
        self.assertEqual([hop["label"] for hop in outbound], ["Saved relay", "Current name"])
        self.assertEqual([hop["id"] for hop in inbound], [RELAY, "self"])
        self.assertEqual(cached[DESTINATION], contact("Old name"))

    async def test_recent_roster_needs_a_current_matching_contact_and_unique_prefix(self):
        duplicate = "cc34" + "ff" * 30
        cached = {DESTINATION: contact("Repeater"), duplicate: contact("Collision", kind=1)}
        radio = await self.simulated_companion(cached)
        for result, error in (
            (Event(EventType.ERROR, {"error_code": 2}), "no longer saved"),
            (Event(EventType.NEXT_CONTACT, {"public_key": duplicate, **contact("Wrong repeater")}), "could not verify"),
            (Event(EventType.NEXT_CONTACT, {"public_key": DESTINATION, **contact("Repeater", mode=1)}), "shares"),
        ):
            with self.subTest(result=result):
                radio.commands.get_contact_by_key = AsyncMock(return_value=result)
                with self.assertRaisesRegex((RuntimeError, ValueError), error):
                    await trace_meshcore(radio, DESTINATION, contacts=cached)
        radio.commands.get_contacts.assert_not_awaited()
        self.assertEqual(radio.frames, [])

    async def test_refuses_unsupported_and_ambiguous_targets_before_sending(self):
        for contacts, error in (
            ({DESTINATION: contact("Flood only", count=-1, mode=-1)}, "learned route"),
            ({DESTINATION: contact("Unsupported", count=1, mode=2, path="ab1234")}, "3-byte"),
            ({DESTINATION: contact("Companion", kind=1)}, "saved MeshCore repeater"),
            ({DESTINATION: contact("Nearby"), "cc99" + "ff" * 30: contact("Other")}, "shares"),
        ):
            with self.subTest(contacts=contacts):
                radio = await self.simulated_companion(contacts)
                with self.assertRaisesRegex(ValueError, error):
                    await trace_meshcore(radio, DESTINATION)
                self.assertEqual(radio.frames, [])
                self.assertEqual(meshcore_trace_targets(contacts), [])

    async def test_timeout_and_wrong_ack_release_subscription(self):
        contacts = {DESTINATION: contact("Remote")}
        radio = await self.simulated_companion(contacts, reply=False)
        with patch("meshcore_trace.TRACE_REPLY_TIMEOUT", 0.01):
            with self.assertRaisesRegex(RuntimeError, "did not return"):
                await trace_meshcore(radio, DESTINATION)
        self.assertEqual(radio.dispatcher.subscriptions, [])

        radio = await self.simulated_companion(contacts, ack=False)
        with self.assertRaisesRegex(RuntimeError, "did not confirm"):
            await trace_meshcore(radio, DESTINATION)
        self.assertEqual(radio.dispatcher.subscriptions, [])
