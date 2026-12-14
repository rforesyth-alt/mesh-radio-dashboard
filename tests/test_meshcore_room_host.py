# SPDX-License-Identifier: GPL-3.0-only
import unittest
from unittest.mock import patch

import support  # noqa: F401
import meshcore_room_host as host


ROOM_KEY = "ab" * 32
OBSOLETE_KEY = "ef" * 32
RADIO = {"frequency": 906.875, "bandwidth": 62.5, "spreading_factor": 8, "coding_rate": 5}


class RoomSerial:
    """Model the firmware's echoed commands and reflected reply frame."""

    def __init__(self, **params):
        self.params = params
        self.port = params["port"]
        self.dtr = self.rts = True
        self.commands = []
        self.reply = b""
        self.opened = self.closed = False
        self.role = "room_server"
        self.name = "Original room"
        self.allow_read_only = "off"
        self.radio = "906.875,62.500,8,5"
        self.clock = "17:24 - 13/12/2026 UTC"
        self.replies = {}

    def open(self):
        if self.dtr or self.rts or self.port != "COM12":
            raise AssertionError("The port must open without asserting either reset line.")
        self.opened = True

    def close(self):
        self.closed = True

    def reset_input_buffer(self):
        self.reply = b""

    def write(self, frame):
        token, command = frame[:-1].decode("utf-8").split("|", 1)
        if frame[-1:] != b"\r" or len(token) != 2:
            raise AssertionError("Expected the reflected MeshCore console protocol.")
        self.commands.append(command)
        if command in self.replies:
            reply = self.replies[command]
            if reply is None:
                self.reply = frame
                return len(frame)
        elif command == "get role":
            reply = "> " + self.role
        elif command == "get public.key":
            reply = "> " + ROOM_KEY.upper()
        elif command == "get name":
            reply = "> " + self.name
        elif command == "ver":
            reply = "1.18.0 (Build: 12 Dec 2026)"
        elif command == "get allow.read.only":
            reply = "> " + self.allow_read_only
        elif command == "get radio":
            reply = "> " + self.radio
        elif command == "clock":
            reply = self.clock
        elif command.startswith("set name "):
            self.name = command.removeprefix("set name ")
            reply = "OK"
        elif command.startswith("set radio "):
            self.radio = command.removeprefix("set radio ")
            reply = "OK - reboot to apply"
        elif command.startswith("set allow.read.only "):
            self.allow_read_only = command.removeprefix("set allow.read.only ")
            reply = "OK"
        elif command.startswith("password "):
            reply = "password now: " + command.removeprefix("password ")
        elif command.startswith("set guest.password "):
            reply = "OK"
        elif command == "advert":
            reply = "OK - Advert sent"
        elif command.startswith("time "):
            self.clock = "17:25 - 13/12/2026 UTC"
            reply = "OK - clock set: " + self.clock
        else:
            raise AssertionError("Unexpected room console command.")
        self.reply = frame + ("  -> " + token + "|" + reply + "\r\n").encode("utf-8")
        return len(frame)

    def read_until(self, expected, size):
        offset = self.reply.find(expected)
        length = min(offset + len(expected) if offset != -1 else len(self.reply), size, 17)
        part, self.reply = self.reply[:length], self.reply[length:]
        return part


class RoomHostTest(unittest.TestCase):
    def setUp(self):
        self.device = RoomSerial(port=None)
        self.serial = self.enterContext(patch.object(host.serial, "Serial", return_value=self.device))

    def test_read_identifies_usb_room_and_exposes_only_public_settings(self):
        result = host.read_room_host("COM12")
        self.assertEqual(result, {"room_key": ROOM_KEY, "name": "Original room", "version": "1.18.0 (Build: 12 Dec 2026)",
                                  "allow_read_only": False, "radio": RADIO, "clock": self.device.clock})
        self.assertEqual(self.serial.call_args.kwargs["baudrate"], 115200)
        self.assertTrue(self.device.opened and self.device.closed)
        self.assertFalse(any("password" in command for command in self.device.commands))

    def test_save_checks_role_and_identity_before_writes(self):
        with self.assertRaisesRegex(ValueError, "different room"):
            host.configure_room_host("COM12", OBSOLETE_KEY, {"name": "New room"})
        self.assertEqual(self.device.commands, ["get role", "get public.key"])
        self.device.role = "repeater"
        with self.assertRaisesRegex(ValueError, "Room Server firmware"):
            host.configure_room_host("COM12", ROOM_KEY, {"name": "New room"})
        self.assertFalse(any(command.startswith("set ") for command in self.device.commands))

    def test_configure_verifies_visible_fields_and_never_exposes_secret_replies(self):
        settings = {"name": "New room 🏠", "admin_password": "admin-test", "guest_password": "guest-test",
                    "allow_read_only": True, "radio": {**RADIO, "bandwidth": 125}}
        result = host.configure_room_host("COM12", ROOM_KEY.upper(), settings)
        self.assertEqual(set(result["applied"]), set(settings))
        self.assertEqual(result["name"], "New room 🏠")
        self.assertTrue(result["allow_read_only"])
        self.assertEqual(result["radio"], settings["radio"])
        self.assertTrue(result["reboot_required"])
        self.assertNotIn("admin-test", repr(result))
        self.assertNotIn("guest-test", repr(result))
        self.assertNotIn("advert", self.device.commands)
        self.assertFalse(any(command.startswith("reboot") for command in self.device.commands))

    def test_rejects_invalid_commands_and_values_before_opening_port(self):
        for changes in ({"name": "Injected\rreboot"}, {"name": "é" * 16}, {"name": "Mesh: club"}, {"guest_password": "a\nb"},
                        {"admin_password": "é" * 8}, {"guest_password": "same", "admin_password": "same"},
                        {"allow_read_only": 1}, {"command": "format"},
                        {"radio": {**RADIO, "frequency": float("inf")}}, {"radio": {**RADIO, "coding_rate": 4}}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                host.configure_room_host("COM12", ROOM_KEY, changes)
        self.serial.assert_not_called()

    def test_partial_save_reports_only_verified_changes_and_generic_error(self):
        self.device.replies["set allow.read.only on"] = "OK"  # The subsequent read still says off.
        result = host.configure_room_host("COM12", ROOM_KEY, {"name": "Saved name", "allow_read_only": True})
        self.assertEqual(result["applied"], ["name"])
        self.assertEqual(result["unconfirmed"], ["allow_read_only"])
        self.assertIn("readback", result["error"])
        self.assertFalse(result["allow_read_only"])

    def test_advert_and_clock_update_require_the_verified_room_key(self):
        with self.assertRaisesRegex(ValueError, "different room"):
            host.announce_room_host("COM12", OBSOLETE_KEY)
        self.assertNotIn("advert", self.device.commands)
        self.assertEqual(host.announce_room_host("COM12", ROOM_KEY), {"room_key": ROOM_KEY, "announced": True})
        with patch.object(host, "time", return_value=1_797_000_000):
            result = host.sync_room_host_clock("COM12", ROOM_KEY)
        self.assertIn("time 1797000000", self.device.commands)
        self.assertEqual(result, {"room_key": ROOM_KEY, "clock": "17:25 - 13/12/2026 UTC"})
