# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import support  # noqa: F401
from dashboard_store import DashboardStore


RADIO = "meshcore:usb:COM4"
OTHER_RADIO = "meshcore:usb:COM7"
ROOM = "ab" * 32
CONTACT = "cd" * 32


class RoomStoreTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = DashboardStore(Path(directory.name) / "dashboard.sqlite3")

    def history(self, radio=RADIO):
        return self.store.snapshot()["inboxes"][radio]

    def test_contact_import_discovers_rooms_without_changing_slots(self):
        roster = {ROOM: {"type": 3, "adv_name": "Club room"}, CONTACT: {"type": 1, "adv_name": "Al"}}
        self.store.record_radio_result(RADIO, "get_contacts", {}, {"event": "contacts", "data": roster})
        self.assertEqual(self.history()["rooms"], {ROOM: "Club room"})
        self.assertEqual(self.history()["contacts"][CONTACT], "Al")
        self.assertEqual(self.history()["channels"], {})

    def test_join_does_not_save_the_password_or_create_a_message(self):
        self.store.record_radio_result(RADIO, "room_join", {"room_key": ROOM, "password": "unique test key"}, {
            "event": "room_joined", "data": {"room_key": ROOM, "room_name": "Club room", "can_post": False}
        })
        self.assertEqual(self.history()["rooms"], {ROOM: "Club room"})
        self.assertEqual(self.history()["messages"], [])
        self.assertNotIn("unique test key", repr(self.store.snapshot()))

    def test_resynced_room_posts_preserve_author_without_duplicate_history(self):
        post = {"event": "contact_message", "data": {
            "room_key": ROOM, "room_name": "Club room", "room_author": CONTACT[:8],
            "pubkey_prefix": ROOM[:12], "text": "An older post", "sender_timestamp": 1700000000,
        }}
        received = self.store.record_radio_result(RADIO, "get_msg", {}, post)["saved_message"]
        duplicate = self.store.record_radio_result(RADIO, "get_msg", {}, post)
        self.store.record_radio_result(OTHER_RADIO, "get_msg", {}, post)
        self.assertEqual(received["room"], ROOM)
        self.assertEqual(received["roomAuthor"], CONTACT[:8])
        self.assertEqual(received["time"], 1700000000 * 1000)
        self.assertNotIn("saved_message", duplicate)
        self.assertEqual(self.history()["messages"], [received])
        self.assertEqual(len(self.history(OTHER_RADIO)["messages"]), 1)

    def test_only_acknowledged_room_post_is_saved_as_sent(self):
        args = {"room_key": ROOM, "msg": "Hello room"}
        reply = {"event": "message_sent", "data": {}}
        self.assertNotIn("saved_message", self.store.record_radio_result(RADIO, "room_send", args, reply))
        accepted = self.store.record_radio_result(RADIO, "room_send", args, {
            "event": "room_posted", "data": {"room_key": ROOM, "room_name": "Club room"}
        })["saved_message"]
        self.assertEqual(accepted["room"], ROOM)
        self.assertEqual(accepted["text"], "Hello room")
        self.assertTrue(accepted["out"])
        self.assertNotIn("channel", accepted)
        self.assertNotIn("peer", accepted)
