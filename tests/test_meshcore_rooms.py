# SPDX-License-Identifier: GPL-3.0-only

import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import support
import bridge
from meshcore.commands import CommandHandler
from meshcore.events import Event, EventDispatcher, EventType
from meshcore.packets import PacketType
from meshcore.reader import MessageReader


RADIO = ("meshcore", "usb", "COM7")
ROOM = "d0" * 32
COMPANION = "ab" * 32
ROOM_PREFIX = bytes.fromhex(ROOM[:12])
AUTHOR_PREFIX = bytes.fromhex(COMPANION[:8])
ACK = b"room"


class SimulatedRoomCompanion:
    is_connected = True

    def __init__(self, *, permissions=2, reply=PacketType.LOGIN_SUCCESS, post_ack=True):
        self.contacts = {
            ROOM: {"public_key": ROOM, "type": 3, "adv_name": "Test room"},
            COMPANION: {"public_key": COMPANION, "type": 1, "adv_name": "Test author"},
        }
        self.dispatcher = EventDispatcher()
        self.reader = MessageReader(self.dispatcher)
        self._reader = SimpleNamespace(contact_nb=len(self.contacts))
        self.commands = CommandHandler()
        self.commands.set_dispatcher(self.dispatcher)
        self.commands.set_connection(self)
        self.commands.set_contact_getter_by_prefix(self.contacts.get)
        self.commands.get_contacts = AsyncMock(return_value=Event(EventType.CONTACTS, self.contacts))
        self.commands.get_contact_by_key = AsyncMock(side_effect=self.get_contact_by_key)
        self.subscribe = self.dispatcher.subscribe
        self.frames = []
        self.inbox = []
        self.permissions = permissions
        self.reply = reply
        self.post_ack = post_ack

    async def get_contact_by_key(self, key):
        contact = self.contacts.get(key.hex())
        if contact is None:
            return Event(EventType.ERROR, {"error_code": 2})
        return Event(EventType.NEXT_CONTACT, contact)

    def unsubscribe(self, subscription):
        subscription.unsubscribe()

    async def disconnect(self):
        self.is_connected = False

    async def send(self, packet):
        frame = bytes(packet)
        self.frames.append(frame)
        if frame[0] == 0x0a:
            await self.reader.handle_rx(self.inbox.pop(0) if self.inbox else bytes((PacketType.NO_MORE_MSGS.value,)))
            return
        if frame[0] == 0x05:
            await self.reader.handle_rx(bytes((PacketType.CURRENT_TIME.value,)) + (1800).to_bytes(4, "little"))
            return
        if frame[0] == 0x1a:
            # An unrelated reply, then the real result. Both can precede the local send confirmation.
            await self.reader.handle_rx(bytes((PacketType.LOGIN_SUCCESS.value, 0)) + b"ignore")
            if self.reply is not None:
                tail = b"" if self.permissions is None else bytes(4) + bytes((self.permissions, 1))
                flag = 2 if self.permissions == 0 else 0
                await self.reader.handle_rx(bytes((self.reply.value, flag)) + ROOM_PREFIX + tail)
        if frame[0] == 0x02:
            await self.reader.handle_rx(bytes((PacketType.ACK.value,)) + b"nope")
            if self.post_ack:
                await self.reader.handle_rx(bytes((PacketType.ACK.value,)) + ACK)
        await self.reader.handle_rx(bytes((PacketType.MSG_SENT.value, 0)) + ACK + (3000).to_bytes(4, "little"))


class MeshCoreRoomTest(unittest.IsolatedAsyncioTestCase):
    async def companion(self, **options):
        radio = SimulatedRoomCompanion(**options)
        await radio.dispatcher.start()
        self.addAsyncCleanup(radio.dispatcher.stop)
        self.enterContext(patch.dict(bridge.radios, {RADIO: radio}, clear=True))
        self.enterContext(patch.dict(bridge.room_sessions, clear=True))
        self.enterContext(patch.dict(bridge.contact_rosters, clear=True))
        self.enterContext(patch.dict(bridge.pending_meshcore_messages, clear=True))
        self.enterContext(patch.dict(bridge.locks, clear=True))
        self.enterContext(patch.object(bridge, "dashboard", None))
        return radio

    async def test_join_and_send_are_confirmed_by_remote_events(self):
        radio = await self.companion()
        joined = await bridge.execute(RADIO, "room_join", {"room_key": ROOM.upper(), "password": "guest password"})
        expected = {"room_key": ROOM, "room_name": "Test room", "can_post": True}
        self.assertEqual(joined, {"event": "room_joined", "data": expected})
        self.assertEqual(radio.frames[0], b"\x1a" + bytes.fromhex(ROOM) + b"guest password")
        self.assertEqual(bridge.radio_status(RADIO)["rooms"], {ROOM: {"can_post": True}})
        posted = await bridge.execute(RADIO, "room_send", {"room_key": ROOM, "msg": "Hello room"})
        self.assertEqual(posted, {"event": "room_posted", "data": {"room_key": ROOM, "room_name": "Test room"}})
        self.assertEqual(radio.frames[-1][7:], ROOM_PREFIX + b"Hello room")
        self.assertEqual(int.from_bytes(radio.frames[-1][3:7], "little"), 1801)
        await bridge.execute(RADIO, "room_send", {"room_key": ROOM, "msg": "Another post"})
        self.assertEqual(int.from_bytes(radio.frames[-1][3:7], "little"), 1802)
        await bridge.close(RADIO)
        self.assertFalse(bridge.radio_status(RADIO).get("rooms"))

    async def test_join_reads_only_the_selected_contact_even_if_the_roster_times_out(self):
        radio = await self.companion()
        radio.commands.get_contacts.side_effect = TimeoutError
        joined = await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": "guest"})
        self.assertEqual(joined["event"], "room_joined")
        radio.commands.get_contact_by_key.assert_awaited_once_with(bytes.fromhex(ROOM))
        radio.commands.get_contacts.assert_not_awaited()

    async def test_join_uses_full_roster_on_older_firmware(self):
        radio = await self.companion()
        radio.commands.get_contact_by_key.side_effect = None
        radio.commands.get_contact_by_key.return_value = Event(EventType.ERROR, {"error_code": 1})
        joined = await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": ""})
        self.assertEqual(joined["event"], "room_joined")
        radio.commands.get_contacts.assert_awaited_once()

    async def test_join_rejects_a_reply_for_a_different_key(self):
        radio = await self.companion()
        radio.commands.get_contact_by_key.side_effect = None
        radio.commands.get_contact_by_key.return_value = Event(EventType.NEXT_CONTACT, {
            "type": 3, "public_key": ROOM[:12] + "f" * 52,
        })
        with self.assertRaisesRegex(RuntimeError, "verify"):
            await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": "guest"})
        self.assertEqual(radio.frames, [])

    async def test_post_reuses_completed_roster_and_blocks_ambiguous_prefix(self):
        radio = await self.companion()
        await bridge.execute(RADIO, "get_contacts", {})
        await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": ""})
        radio.commands.get_contacts.side_effect = TimeoutError
        posted = await bridge.execute(RADIO, "room_send", {"room_key": ROOM, "msg": "Hello room"})
        self.assertEqual(posted["event"], "room_posted")
        radio.commands.get_contacts.assert_awaited_once()
        other = ROOM[:12] + "ff" * 26
        radio.contacts[other] = {"public_key": other, "type": 1}
        with self.assertRaisesRegex(ValueError, "shares its key prefix"):
            await bridge.execute(RADIO, "room_send", {"room_key": ROOM, "msg": "wrong destination"})
        self.assertEqual(sum(frame[0] == 2 for frame in radio.frames), 1)

    async def test_read_only_and_unjoined_rooms_never_transmit_posts(self):
        radio = await self.companion(permissions=1)
        with self.assertRaisesRegex(ValueError, "Join"):
            await bridge.execute(RADIO, "room_send", {"room_key": ROOM, "msg": "unsent"})
        joined = await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": ""})
        self.assertIs(joined["data"]["can_post"], False)
        with self.assertRaisesRegex(ValueError, "read-only"):
            await bridge.execute(RADIO, "room_send", {"room_key": ROOM, "msg": "unsent"})
        self.assertEqual(len(radio.frames), 1)

    async def test_legacy_login_does_not_claim_write_permission(self):
        await self.companion(permissions=None)
        joined = await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": ""})
        self.assertIsNone(joined["data"]["can_post"])

    async def test_admin_status_requires_a_verified_admin_login_for_that_radio_and_room(self):
        radio = await self.companion()
        await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": "guest"})
        with self.assertRaisesRegex(ValueError, "admin"):
            await bridge.execute(RADIO, "room_admin_status", {"room_key": ROOM})
        radio.permissions = 3
        joined = await bridge.execute(RADIO, "room_admin_login", {"room_key": ROOM, "password": "admin"})
        self.assertTrue(joined["data"]["is_admin"])
        self.assertTrue(bridge.radio_status(RADIO)["rooms"][ROOM]["is_admin"])
        with patch.object(bridge, "read_room_admin", new=AsyncMock(return_value={"status": {"battery_mv": 4000}})) as read:
            result = await bridge.execute(RADIO, "room_admin_status", {"room_key": ROOM})
        self.assertEqual(result["event"], "room_admin_status")
        self.assertEqual(result["data"]["status"], {"battery_mv": 4000})
        read.assert_awaited_once_with(radio, ROOM, bridge.room_sessions[RADIO][ROOM])

    async def test_invalid_password_and_post_are_rejected_before_transmission(self):
        radio = await self.companion()
        with self.assertRaisesRegex(ValueError, "15 UTF-8 bytes"):
            await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": "🙂" * 4})
        with self.assertRaisesRegex(ValueError, "invalid"):
            await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": "abc\x00def"})
        self.assertEqual(radio.frames, [])
        await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": ""})
        with self.assertRaisesRegex(ValueError, "150 UTF-8 bytes"):
            await bridge.execute(RADIO, "room_send", {"room_key": ROOM, "msg": "🙂" * 38})
        self.assertEqual(len(radio.frames), 1)

    async def test_login_rejection_and_bad_target_never_mark_joined(self):
        radio = await self.companion(reply=PacketType.LOGIN_FAILED)
        with self.assertRaisesRegex(ValueError, "saved MeshCore room"):
            await bridge.execute(RADIO, "room_join", {"room_key": COMPANION, "password": "private"})
        self.assertEqual(radio.frames, [])
        with self.assertRaisesRegex(ValueError, "rejected"):
            await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": "private"})
        self.assertFalse(bridge.radio_status(RADIO).get("rooms"))

    async def test_wrong_room_reply_never_joins_and_password_stays_out_of_sdk_debug_log(self):
        radio = await self.companion(reply=None)
        password = "room secret"
        with patch("meshcore_rooms.LOGIN_REPLY_TIMEOUT", 0.02), self.assertLogs("meshcore", "DEBUG") as logs:
            with self.assertRaisesRegex(RuntimeError, "room server did not reply"):
                await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": password})
            logging.getLogger("meshcore").debug("normal diagnostic")
        self.assertNotIn(password.encode().hex(), "\n".join(logs.output))
        self.assertNotIn(password, "\n".join(logs.output))
        self.assertTrue(any("normal diagnostic" in entry for entry in logs.output))
        self.assertEqual(radio.dispatcher.subscriptions, [])
        self.assertFalse(bridge.radio_status(RADIO).get("rooms"))

    def test_room_transmissions_require_confirmation_at_the_http_boundary(self):
        handler = SimpleNamespace(path="/api/action", reply=Mock())
        for action in ("room_join", "room_send", "room_admin_login", "room_admin_status",
                       "room_admin_settings", "room_admin_save_settings"):
            with self.subTest(action=action), patch.object(bridge, "execute") as execute:
                bridge.Handler.apply_request(handler, {"action": action, "radio": ":".join(RADIO)})
                handler.reply.assert_called_with({"error": "Confirm this action before sending it to the radio."}, 400)
                execute.assert_not_called()

    async def test_remote_settings_require_admin_for_this_room(self):
        radio = await self.companion()
        await bridge.execute(RADIO, "room_join", {"room_key": ROOM})
        with self.assertRaisesRegex(ValueError, "admin"):
            await bridge.execute(RADIO, "room_admin_settings", {"room_key": ROOM})
        self.assertEqual([frame[0] for frame in radio.frames], [0x1a])

    async def test_remote_settings_verify_destination_match_and_preserve_inbox_traffic(self):
        radio = await self.companion(permissions=3)
        await bridge.execute(RADIO, "room_admin_login", {"room_key": ROOM, "password": "test admin"})
        values = {"name": "Test room", "allow.read.only": "off", "radio": "915.000,250.0,10,5"}
        stamp = (200).to_bytes(4, "little")
        frame_type = bytes((PacketType.CONTACT_MSG_RECV.value,))
        room_header = frame_type + ROOM_PREFIX + b"\xff"
        seen = []

        async def send_cmd(dest, request, *, dst_type):
            self.assertEqual(dest, bytes.fromhex(ROOM))
            self.assertEqual(dst_type, 3)
            seen.append(request[3:])
            tag = request[:3].encode()
            verb, field, *args = request[3:].split(" ")
            if field == "public.key":
                radio.inbox.extend([
                    room_header + b"\x02" + stamp + AUTHOR_PREFIX + b"An ordinary room post",
                    frame_type + b"ignore\xff\x01" + stamp + tag + b"> wrong server",
                    room_header + b"\x01" + stamp + (b"~Z|" if tag != b"~Z|" else b"~Y|") + b"> stale settings",
                ])
                reply = "> " + ROOM
            elif verb == "get":
                reply = "> " + values[field]
            else:
                values[field] = " ".join(args)
                reply = "OK"
            radio.inbox.append(room_header + b"\x01" + stamp + tag + reply.encode())
            return Event(EventType.MSG_SENT, {"suggested_timeout": 1500})

        radio.commands.send_cmd = AsyncMock(side_effect=send_cmd)
        result = await bridge.execute(RADIO, "room_admin_save_settings",
                                      {"room_key": ROOM, "changes": {"name": "New room", "allow_read_only": True}})
        self.assertEqual(result["event"], "room_admin_settings_saved")
        self.assertCountEqual(result["data"]["applied"], ["name", "allow_read_only"])
        self.assertEqual(seen[0], "get public.key")
        self.assertEqual(result["data"]["name"], "New room")
        self.assertIs(result["data"]["allow_read_only"], True)
        radio.inbox.extend([room_header + b"\x01" + stamp + b"~Y|> late settings",
                            room_header + b"\x00" + stamp + b"Ordinary DM"])
        message = await bridge.execute(RADIO, "get_msg", {})
        self.assertEqual(message["data"]["text"], "An ordinary room post")
        self.assertEqual(message["data"]["room_key"], ROOM)
        self.assertEqual((await bridge.execute(RADIO, "get_msg", {}))["data"]["text"], "Ordinary DM")
        self.assertEqual((await bridge.execute(RADIO, "get_msg", {}))["event"], "no_more_messages")
        radio.commands.send_statusreq = AsyncMock(return_value=Event(EventType.MSG_SENT, {
            "expected_ack": (1807).to_bytes(4, "little"),
        }))
        posted = await bridge.execute(RADIO, "room_send", {"room_key": ROOM, "msg": "After remote settings"})
        self.assertEqual(posted["event"], "room_posted")
        self.assertEqual(int.from_bytes(radio.frames[-1][3:7], "little"), 1807)
        self.assertFalse(bridge.room_sessions[RADIO][ROOM].cli_clock)
        with TemporaryDirectory() as data:
            store = bridge.DashboardStore(Path(data) / "dashboard.sqlite3")
            radio.commands.get_time = AsyncMock(return_value=Event(EventType.CURRENT_TIME, {"time": 1809}))
            with patch.object(bridge, "dashboard", store):
                read = await bridge.execute(RADIO, "room_admin_settings", {"room_key": ROOM})
            self.assertEqual(read["data"]["editable"], ["name", "allow_read_only"])
            self.assertEqual(read["data"]["radio"]["frequency"], 915)
            messages = store.snapshot()["inboxes"][":".join(RADIO)]["messages"]
            self.assertEqual([(message["room"], message["text"]) for message in messages],
                             [(ROOM, "An ordinary room post")])

    async def test_remote_settings_never_write_if_full_key_reply_differs(self):
        radio = await self.companion(permissions=3)
        await bridge.execute(RADIO, "room_admin_login", {"room_key": ROOM, "password": "test admin"})

        async def send_cmd(dest, request, *, dst_type):
            response = (request[:3] + "> " + ROOM[:12] + "ff" * 26).encode()
            radio.inbox.append(bytes((PacketType.CONTACT_MSG_RECV.value,)) + ROOM_PREFIX
                               + b"\xff\x01" + (201).to_bytes(4, "little") + response)
            return Event(EventType.MSG_SENT, {})

        radio.commands.send_cmd = AsyncMock(side_effect=send_cmd)
        with self.assertRaisesRegex(ValueError, "public key"):
            await bridge.execute(RADIO, "room_admin_save_settings",
                                 {"room_key": ROOM, "changes": {"name": "New room"}})
        radio.commands.send_cmd.assert_awaited_once()

    async def test_room_ack_timeout_does_not_retry_or_claim_delivery(self):
        radio = await self.companion(post_ack=False)
        await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": ""})
        with patch("meshcore_rooms.POST_ACK_TIMEOUT", 0.02):
            with self.assertRaisesRegex(RuntimeError, "did not acknowledge"):
                await bridge.execute(RADIO, "room_send", {"room_key": ROOM, "msg": "once"})
        self.assertEqual(sum(frame[0] == 0x02 for frame in radio.frames), 1)
        self.assertFalse(bridge.radio_status(RADIO).get("rooms"))

    async def test_inbox_keeps_server_and_author_separate_from_direct_messages(self):
        radio = await self.companion()
        header = bytes((PacketType.CONTACT_MSG_RECV.value,)) + ROOM_PREFIX + b"\xff"
        stamp = (200).to_bytes(4, "little")
        radio.inbox.extend([
            header + b"\x02" + stamp + AUTHOR_PREFIX + b"Missed room post",
            header + b"\x00" + stamp + b"Other contact text",
        ])
        room_message = (await bridge.execute(RADIO, "get_msg", {}))["data"]
        self.assertEqual(room_message["room_key"], ROOM)
        self.assertEqual(room_message["room_author"], AUTHOR_PREFIX.hex())
        self.assertEqual(room_message["room_name"], "Test room")
        self.assertEqual(room_message["pubkey_prefix"], ROOM_PREFIX.hex())
        self.assertEqual(room_message["text"], "Missed room post")
        direct_message = (await bridge.execute(RADIO, "get_msg", {}))["data"]
        self.assertNotIn("room_key", direct_message)
        self.assertEqual(direct_message["text"], "Other contact text")

    async def test_joined_room_backlog_stays_in_room_when_contact_cache_is_cold(self):
        radio = await self.companion()
        room = radio.contacts.pop(ROOM)
        radio.commands.get_contact_by_key.side_effect = None
        radio.commands.get_contact_by_key.return_value = Event(EventType.NEXT_CONTACT, room)
        radio.commands.get_contacts.side_effect = TimeoutError
        await bridge.execute(RADIO, "room_join", {"room_key": ROOM, "password": ""})
        radio.inbox.append(bytes((PacketType.CONTACT_MSG_RECV.value,)) + ROOM_PREFIX + b"\xff\x02"
                           + (200).to_bytes(4, "little") + AUTHOR_PREFIX + b"Room backlog")
        message = (await bridge.execute(RADIO, "get_msg", {}))["data"]
        self.assertEqual(message["room_key"], ROOM)
        self.assertEqual(message["room_author"], AUTHOR_PREFIX.hex())
        self.assertEqual(message["room_name"], "Test room")
        radio.commands.get_contacts.assert_not_awaited()
