# SPDX-License-Identifier: GPL-3.0-only
import struct
import unittest
from unittest.mock import AsyncMock, patch

import support  # noqa: F401
from meshcore.commands import CommandHandler
from meshcore.events import Event, EventDispatcher, EventType
from meshcore.packets import PacketType
from meshcore.reader import MessageReader
from meshcore_room_admin import read_room_admin, verify_room_admin


ROOM = "ab" * 32
PREFIX = bytes.fromhex(ROOM[:12])
OTHER_PREFIX = b"other!"
STATS = struct.pack("<HHhh8IHh4H", 4180, 0, -113, -76, 520, 18, 20, 310,
                    15, 3, 515, 5, 0, 24, 9, 2, 11, 12)
VOLTAGE = bytes((1, 116)) + (425).to_bytes(2, "big")


class Companion:
    def __init__(self, *, permissions=3, respond=True):
        self.dispatcher = EventDispatcher()
        self.reader = MessageReader(self.dispatcher)
        self.commands = CommandHandler()
        self.commands.set_dispatcher(self.dispatcher)
        self.commands.set_connection(self)
        contact = {"type": 3, "public_key": ROOM, "adv_name": "Test club room"}
        self.contacts = {ROOM: contact}
        self.commands.get_contact_by_key = AsyncMock(return_value=Event(EventType.NEXT_CONTACT, contact))
        self.subscribe = self.dispatcher.subscribe
        self.frames = []
        self.permissions = permissions
        self.respond = respond

    def unsubscribe(self, subscription):
        subscription.unsubscribe()

    async def send(self, packet):
        wire = bytes(packet)
        self.frames.append(wire)
        if wire[0] == 0x1a:
            flags = 1 if self.permissions == 3 else 0
            await self.reader.handle_rx(bytes((PacketType.LOGIN_SUCCESS.value, flags)) + PREFIX
                                        + bytes(4) + bytes((self.permissions, 1)))
        elif wire[0] == 0x1b:
            header = bytes((PacketType.STATUS_RESPONSE.value, 0))
            await self.reader.handle_rx(header + OTHER_PREFIX + struct.pack("<52x"))
            if self.respond:
                await self.reader.handle_rx(header + PREFIX + STATS)
        elif wire[0] == 0x27:
            header = bytes((PacketType.TELEMETRY_RESPONSE.value, 0))
            if self.respond:
                await self.reader.handle_rx(header + PREFIX + VOLTAGE)
        else:
            raise AssertionError("Unexpected command")
        await self.reader.handle_rx(bytes((PacketType.MSG_SENT.value, 0)) + b"ack!" + (1200).to_bytes(4, "little"))


class RoomAdminTest(unittest.IsolatedAsyncioTestCase):
    async def companion(self, **args):
        device = Companion(**args)
        await device.dispatcher.start()
        self.addAsyncCleanup(device.dispatcher.stop)
        return device

    async def test_blank_admin_password_cannot_reuse_firmware_access(self):
        device = await self.companion()
        with self.assertRaisesRegex(ValueError, "admin password"):
            await verify_room_admin(device, ROOM, "")
        self.assertEqual(device.frames, [])

    async def test_room_join_with_posting_access_is_not_admin(self):
        device = await self.companion(permissions=2)
        with self.assertRaisesRegex(ValueError, "administrator"):
            await verify_room_admin(device, ROOM, "write only")
        self.assertEqual([frame[0] for frame in device.frames], [0x1a])
        self.assertFalse(device.dispatcher.subscriptions)

    async def test_admin_reads_only_early_replies_from_requested_room(self):
        device = await self.companion()
        session = await verify_room_admin(device, ROOM, "private admin")
        self.assertTrue(session.is_admin)
        settings = await read_room_admin(device, ROOM, session)
        self.assertEqual([frame[0] for frame in device.frames], [0x1a, 0x1b, 0x27])
        self.assertEqual(device.frames[1][1:], bytes.fromhex(ROOM))
        self.assertEqual(device.frames[2][4:], bytes.fromhex(ROOM))
        self.assertEqual(settings["status"]["battery_mv"], 4180)
        self.assertEqual(settings["status"]["total_posts"], 11)
        self.assertEqual(settings["status"]["post_deliveries"], 12)
        self.assertEqual(settings["status"]["last_snr_db"], 6)
        self.assertEqual(settings["telemetry"], [{"channel": 1, "type": "voltage", "value": 4.25, "unit": "V"}])
        self.assertEqual(settings["warnings"], [])
        self.assertNotIn("private admin", repr(settings))
        self.assertFalse(device.dispatcher.subscriptions)

    async def test_unrelated_push_cannot_fill_status_on_timeout(self):
        device = await self.companion(respond=False)
        session = await verify_room_admin(device, ROOM, "private admin")
        with patch("meshcore_room_admin.REPLY_TIMEOUT", 0.01):
            result = await read_room_admin(device, ROOM, session)
        self.assertIsNone(result["status"])
        self.assertEqual(result["telemetry"], [])
        self.assertEqual(len(result["warnings"]), 2)
        self.assertFalse(device.dispatcher.subscriptions)
