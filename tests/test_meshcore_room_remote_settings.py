# SPDX-License-Identifier: GPL-3.0-only
import unittest

import support  # noqa: F401
from meshcore_room_remote_settings import RoomCommandTimeout, read_remote_room_settings, save_remote_room_settings


class RoomCommands:
    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = []

    async def __call__(self, command, *, secret=False):
        self.calls.append((command, secret))
        expected, expected_secret, reply = self.steps.pop(0)
        if (command, secret) != (expected, expected_secret):
            raise AssertionError("Unexpected mesh command or credential handling.")
        if isinstance(reply, Exception):
            raise reply
        return reply


class RemoteRoomSettingsTest(unittest.IsolatedAsyncioTestCase):
    async def test_read_returns_typed_public_settings(self):
        commands = RoomCommands(
            ("get name", False, "> Texas room"),
            ("get allow.read.only", False, "> off"),
            ("get radio", False, "> 906.875,62.5,8,5"),
        )
        settings = await read_remote_room_settings(commands)
        self.assertEqual(settings["name"], "Texas room")
        self.assertIs(settings["allow_read_only"], False)
        self.assertEqual(settings["radio"], {
            "frequency": 906.875, "bandwidth": 62.5, "spreading_factor": 8, "coding_rate": 5,
        })
        self.assertEqual(settings["editable"], ["name", "allow_read_only"])
        self.assertNotIn("error", settings)
        self.assertFalse(commands.steps)

    async def test_read_hides_a_firmware_reply_for_an_unavailable_setting(self):
        commands = RoomCommands(
            ("get name", False, "> Texas room"),
            ("get allow.read.only", False, "unexpected internal reply"),
            ("get radio", False, "> 906.875,62.5,8,5"),
        )
        settings = await read_remote_room_settings(commands)
        self.assertNotIn("allow_read_only", settings)
        self.assertNotIn("allow_read_only", settings["editable"])
        self.assertIn("radio", settings)
        self.assertTrue(settings["warnings"])
        self.assertNotIn("unexpected internal reply", str(settings))

    async def test_read_returns_partial_settings_after_contact_times_out(self):
        commands = RoomCommands(
            ("get name", False, "> Texas room"),
            ("get allow.read.only", False, RoomCommandTimeout()),
        )
        settings = await read_remote_room_settings(commands)
        self.assertEqual(settings["name"], "Texas room")
        self.assertNotIn("radio", settings)
        self.assertTrue(settings["warnings"])

    async def test_read_returns_no_edit_controls_if_first_command_times_out(self):
        commands = RoomCommands(("get name", False, RoomCommandTimeout()))
        settings = await read_remote_room_settings(commands)
        self.assertEqual(settings["editable"], [])
        self.assertTrue(settings["error"])
        self.assertEqual(len(commands.calls), 1)

    async def test_write_reads_both_public_fields_back(self):
        commands = RoomCommands(
            ("set name Texas room", False, "OK"),
            ("get name", False, "> Texas room"),
            ("set allow.read.only off", False, "OK"),
            ("get allow.read.only", False, "> off"),
        )
        settings = await save_remote_room_settings(commands, {
            "name": " Texas room ", "allow_read_only": False,
        })
        self.assertEqual(settings["applied"], ["name", "allow_read_only"])
        self.assertEqual(settings["name"], "Texas room")
        self.assertIs(settings["allow_read_only"], False)
        self.assertNotIn("error", settings)
        self.assertFalse(commands.steps)

    async def test_write_rejects_malformed_and_unsupported_fields_before_sending(self):
        invalid = (
            {}, {"name": "bad\nreboot"}, {"allow_read_only": 1}, {"name": "safe", "reboot": True},
            {"admin_password": "new admin"}, {"radio": {}}, {"guest_password": "new guest"},
        )
        for changes in invalid:
            with self.subTest(changes=changes):
                commands = RoomCommands()
                with self.assertRaises(ValueError):
                    await save_remote_room_settings(commands, changes)
                self.assertEqual(commands.calls, [])

    async def test_write_returns_partial_progress_when_firmware_readback_disagrees(self):
        commands = RoomCommands(
            ("set name Texas room", False, "OK"),
            ("get name", False, "> Texas room"),
            ("set allow.read.only off", False, "OK"),
            ("get allow.read.only", False, "> on"),
        )
        settings = await save_remote_room_settings(commands, {
            "name": "Texas room", "allow_read_only": False,
        })
        self.assertEqual(settings["applied"], ["name"])
        self.assertEqual(settings["unconfirmed"], ["allow_read_only"])
        self.assertIs(settings["allow_read_only"], True)
        self.assertTrue(settings["error"])

    async def test_write_reports_unknown_outcome_and_stops_after_timeout(self):
        commands = RoomCommands(("set name Texas room", False, RoomCommandTimeout()))
        settings = await save_remote_room_settings(commands, {"name": "Texas room", "allow_read_only": True})
        self.assertEqual(settings["applied"], [])
        self.assertEqual(settings["unconfirmed"], ["name"])
        self.assertTrue(settings["error"])
        self.assertNotIn("name", settings)
        self.assertEqual(len(commands.calls), 1)

    async def test_write_discards_unrecognized_firmware_reply(self):
        commands = RoomCommands(("set name Texas room", False, "unexpected internal reply"))
        settings = await save_remote_room_settings(commands, {"name": "Texas room"})
        self.assertEqual(settings["applied"], [])
        self.assertEqual(settings["unconfirmed"], ["name"])
        self.assertTrue(settings["error"])
        self.assertNotIn("unexpected internal reply", str(settings))

    async def test_write_reports_rejection_separately_from_uncertainty(self):
        commands = RoomCommands(("set name Texas room", False, "Error, bad chars"))
        settings = await save_remote_room_settings(commands, {"name": "Texas room", "allow_read_only": True})
        self.assertEqual(settings["applied"], [])
        self.assertEqual(settings["unconfirmed"], [])
        self.assertIn("rejected", settings["error"])
        self.assertEqual(len(commands.calls), 1)
