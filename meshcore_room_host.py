# SPDX-License-Identifier: GPL-3.0-only
"""Configure a MeshCore Room Server's verified USB console."""

from contextlib import contextmanager, suppress
from math import isclose
import re
from secrets import randbelow
from time import monotonic, time

import serial


_PUBLIC_KEY = re.compile(r"[0-9A-Fa-f]{64}")
_CLOCK = re.compile(r"\d{2}:\d{2} - \d{1,2}/\d{1,2}/\d{4} UTC")
_VERSION = re.compile(r"v?\d+\.\d+[A-Za-z0-9._+-]*(?: \(Build: [A-Za-z0-9 :/-]{1,64}\))?")
_LABELS = {"name": "room name", "admin_password": "admin password", "guest_password": "guest password",
           "allow_read_only": "read-only access", "radio": "LoRa settings"}
_RADIO_FIELDS = ("frequency", "bandwidth", "spreading_factor", "coding_rate")
_REPLY_TIMEOUT = 1.5
_REPLY_LIMIT = 4096


class _NoReply(TimeoutError):
    """The console did not return a complete, matching reply."""


class _RoomConsole:
    def __init__(self, connection):
        self.connection = connection
        self.sequence = randbelow(256)

    def command(self, command):
        # The Room Server echoes the typed line and returns the same two-byte tag
        # with its actual reply. Ignore echoes, diagnostic output, and other tags.
        self.sequence = (self.sequence + 1) % 256
        tag = f"{self.sequence:02x}|".encode("ascii")
        frame = tag + command.encode("utf-8") + b"\r"
        marker = b"-> " + tag
        deadline = monotonic() + _REPLY_TIMEOUT
        pending = b""
        received = 0
        try:
            self.connection.reset_input_buffer()
            if self.connection.write(frame) != len(frame):
                raise _NoReply("The room server did not confirm the USB command.")
            while monotonic() < deadline and received < _REPLY_LIMIT:
                chunk = self.connection.read_until(b"\n", size=256)
                received += len(chunk)
                pending += chunk
                while b"\n" in pending:
                    line, _, pending = pending.partition(b"\n")
                    for part in line.split(b"\r"):
                        part = part.lstrip(b" \t")
                        if part.startswith(marker):
                            try:
                                return part[len(marker):].decode("utf-8")
                            except UnicodeDecodeError:
                                raise _NoReply("The room server returned an invalid USB reply.") from None
        except OSError:
            raise _NoReply("The room server did not confirm the USB command.") from None
        raise _NoReply("The room server did not confirm the USB command.")

    def read_public(self, command):
        try:
            return self.command(command)
        except _NoReply:
            return None


@contextmanager
def _open_console(port):
    connection = serial.Serial(port=None, baudrate=115200, timeout=0.12, write_timeout=1)
    try:
        connection.dtr = False
        connection.rts = False
        connection.port = port
        try:
            connection.open()
        except OSError:
            raise RuntimeError("Could not open the room server's USB port. Check the cable and close other serial tools.") from None
        yield _RoomConsole(connection)
    finally:
        with suppress(OSError):
            connection.close()


def _value(reply):
    return reply[2:] if reply is not None and reply.startswith("> ") else None


def _expected_room_key(expected_key):
    if not isinstance(expected_key, str) or _PUBLIC_KEY.fullmatch(expected_key) is None:
        raise ValueError("Read the room server over USB before making changes.")
    return expected_key.lower()


def _room_key(console, expected=None):
    role = _value(console.read_public("get role"))
    if role is None or role.strip().lower().replace("_", " ").replace("-", " ") != "room server":
        raise ValueError("This USB port did not verify MeshCore Room Server firmware. Check the firmware and port.")
    key = _value(console.read_public("get public.key"))
    if key is None or _PUBLIC_KEY.fullmatch(key) is None:
        raise RuntimeError("The room server did not provide a valid public key over USB.")
    key = key.lower()
    if expected is not None and key != expected:
        raise ValueError("This USB port has a different room server. Read the room again before making changes.")
    return key


def _radio_settings(values):
    if not isinstance(values, dict) or values.keys() != set(_RADIO_FIELDS):
        raise ValueError("Enter the frequency, bandwidth, spreading factor, and coding rate together.")
    checked = {}
    for field, minimum, maximum in zip(_RADIO_FIELDS, (150, 7, 5, 5), (2500, 500, 12, 8), strict=True):
        value = values[field]
        valid_types = (int, float) if field in ("frequency", "bandwidth") else (int,)
        if type(value) not in valid_types or not minimum <= value <= maximum:
            raise ValueError("Enter valid MeshCore LoRa settings for the room server.")
        checked[field] = round(value, 3)
    return checked


def _radio_readback(reply):
    values = _value(reply)
    if values is None:
        return None
    try:
        frequency, bandwidth, sf, cr = values.split(",")
        return _radio_settings(dict(zip(_RADIO_FIELDS, (float(frequency), float(bandwidth), int(sf), int(cr)), strict=True)))
    except ValueError:
        return None


def _read_setting(console, field):
    if field == "name":
        return _value(console.read_public("get name"))
    if field == "allow_read_only":
        return {"on": True, "off": False}.get(_value(console.read_public("get allow.read.only")))
    return _radio_readback(console.read_public("get radio"))


def _clock_text(reply):
    return reply if reply is not None and _CLOCK.fullmatch(reply) else None


def _read_profile(console, key):
    name = _read_setting(console, "name")
    version = console.read_public("ver")
    return {"room_key": key, "name": name if name is not None and name.isprintable() else None,
            "version": version if version is not None and _VERSION.fullmatch(version) else None,
            "allow_read_only": _read_setting(console, "allow_read_only"), "radio": _read_setting(console, "radio"),
            "clock": _clock_text(console.read_public("clock"))}


def read_room_host(port):
    """Read the connected Room Server's identity and public USB settings."""
    with _open_console(port) as console:
        return _read_profile(console, _room_key(console))


def _write_plan(changes):
    if not isinstance(changes, dict) or not changes or changes.keys() - _LABELS.keys():
        raise ValueError("Choose which room settings to save.")
    plan = {}
    for field, label in _LABELS.items():
        if field not in changes:
            continue
        value = changes[field]
        if field in ("name", "admin_password", "guest_password"):
            if field == "name" and isinstance(value, str):
                value = value.strip()
            limit = 31 if field == "name" else 15
            if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value.encode("utf-8")) > limit:
                raise ValueError(f"Enter a {label} of 1–{limit} UTF-8 bytes without control characters.")
            if field == "name" and any(character in value for character in "[]\\:,?*"):
                raise ValueError("A MeshCore room name cannot contain brackets, backslashes, colons, commas, question marks, or asterisks.")
        elif field == "allow_read_only":
            if type(value) is not bool:
                raise ValueError("Choose whether to allow read-only room access.")
        else:
            value = _radio_settings(value)
        plan[field] = value
    if "admin_password" in plan and plan["admin_password"] == plan.get("guest_password"):
        raise ValueError("Choose different admin and guest passwords.")
    return plan


def _set_command(field, value):
    if field == "name":
        return "set name " + value
    if field == "admin_password":
        return "password " + value
    if field == "guest_password":
        return "set guest.password " + value
    if field == "allow_read_only":
        return "set allow.read.only " + ("on" if value else "off")
    return "set radio " + ",".join(str(value[key]) for key in _RADIO_FIELDS)


def _confirmed(field, value, reply):
    if field == "admin_password":
        return reply == "password now: " + value
    if field == "radio":
        return reply in ("OK", "OK - reboot to apply")
    return reply == "OK"


def _matches(field, readback, written):
    if field == "radio" and readback is not None:
        return all(isclose(readback[key], written[key], rel_tol=0, abs_tol=0.001) for key in _RADIO_FIELDS)
    return readback == written


def configure_room_host(port, expected_key, changes):
    """Save verified settings over USB and report progress if a write fails."""
    expected_key = _expected_room_key(expected_key)
    plan = _write_plan(changes)
    with _open_console(port) as console:
        profile = _read_profile(console, _room_key(console, expected_key))
        profile["applied"] = []
        for field, value in plan.items():
            if field in profile and profile[field] == value:
                continue
            try:
                reply = console.command(_set_command(field, value))
            except _NoReply:
                profile.update(error=f"The room server did not confirm the {_LABELS[field]} change.", unconfirmed=[field])
                break
            if not _confirmed(field, value, reply):
                profile["error"] = f"The room server did not accept the {_LABELS[field]} change."
                break
            if field == "radio":
                profile["reboot_required"] = True
            if field in profile:
                profile[field] = _read_setting(console, field)
                if not _matches(field, profile[field], value):
                    profile.update(error=f"Room server readback did not verify the {_LABELS[field]} change.", unconfirmed=[field])
                    break
            profile["applied"].append(field)
        return profile


def announce_room_host(port, expected_key):
    """Explicitly ask this verified Room Server to advertise over the mesh."""
    expected_key = _expected_room_key(expected_key)
    with _open_console(port) as console:
        key = _room_key(console, expected_key)
        if console.command("advert") != "OK - Advert sent":
            raise RuntimeError("The room server did not confirm its announcement.")
        return {"room_key": key, "announced": True}


def sync_room_host_clock(port, expected_key):
    """Use the computer's current time for the verified Room Server."""
    expected_key = _expected_room_key(expected_key)
    with _open_console(port) as console:
        key = _room_key(console, expected_key)
        reply = console.command(f"time {int(time())}")
        if "clock cannot go backwards" in reply.lower():
            raise ValueError("The room server's clock can only be advanced. Check its current time before changing it.")
        if not reply.startswith("OK - clock set: "):
            raise RuntimeError("The room server did not confirm the clock change.")
        readback = _clock_text(console.read_public("clock"))
        if readback is None:
            raise RuntimeError("The room server acknowledged the clock change, but readback failed.")
        return {"room_key": key, "clock": readback}
