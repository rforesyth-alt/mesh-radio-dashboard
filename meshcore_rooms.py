# SPDX-License-Identifier: GPL-3.0-only
"""Join MeshCore room servers and identify their posts in the companion inbox."""

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, replace
import logging
import re

from meshcore.events import EventType
from meshcore.packets import AdvType, TxtType


ROOM_SETTINGS_ACTIONS = {"room_admin_settings", "room_admin_save_settings"}
ROOM_ACTIONS = {"room_join", "room_send", "room_admin_login", "room_admin_status"} | ROOM_SETTINGS_ACTIONS
ROOM_TYPE = AdvType.ROOM.value
# A companion can have hundreds of contacts to read over Bluetooth.
CONTACT_TIMEOUT = 20
SEND_TIMEOUT = 6
LOGIN_REPLY_TIMEOUT = 25
POST_ACK_TIMEOUT = 25
MAX_PASSWORD_BYTES = 15
MAX_POST_BYTES = 150
PUBLIC_KEY = re.compile(r"[a-fA-F0-9]{64}")
CONTACT_PREFIX = re.compile(r"[a-fA-F0-9]{12}")
AUTHOR_PREFIX = re.compile(r"[a-fA-F0-9]{8}")

# These SDK loggers can log the complete command bytes at DEBUG, including a room
# password. Silence them during the write without changing other radios' logging.
_sending_password = ContextVar("sending_room_password", default=False)


def _safe_to_log(_record):
    return not _sending_password.get()


for _logger in ("meshcore", "bleak.backends.winrt.client", "bleak.backends.bluezdbus.client",
                "bleak.backends.corebluetooth.client"):
    logging.getLogger(_logger).addFilter(_safe_to_log)


@dataclass(frozen=True)
class RoomSession:
    can_post: bool | None
    room_name: str
    last_timestamp: int = 0
    is_admin: bool = False
    cli_clock: bool = False


class RoomPostUnconfirmed(RuntimeError):
    """The local radio accepted a send but the room reply was absent."""


def room_public_key(value):
    if not isinstance(value, str) or PUBLIC_KEY.fullmatch(value) is None:
        raise ValueError("Choose a saved MeshCore room server.")
    return value.lower()


def validate_room_text(value, *, password=False):
    limit = MAX_PASSWORD_BYTES if password else MAX_POST_BYTES
    label = "Room password" if password else "Room message"
    if not isinstance(value, str) or "\0" in value or (not password and not value.strip()):
        raise ValueError(f"{label} is invalid.")
    try:
        length = len(value.encode("utf-8"))
    except UnicodeError:
        raise ValueError(f"{label} contains an invalid character.") from None
    if length > limit:
        raise ValueError(f"{label} can use at most {limit} UTF-8 bytes.")


async def read_room_contacts(device, *, timeout=45):
    try:
        result = await asyncio.wait_for(device.commands.get_contacts(), timeout)
    except TimeoutError:
        raise RuntimeError("The radio timed out reading its saved contacts.") from None
    if result is None or result.type != EventType.CONTACTS or not isinstance(result.payload, dict):
        raise RuntimeError("The radio did not return its saved contacts.")
    count = getattr(getattr(device, "_reader", None), "contact_nb", None)
    if count is not None and len(result.payload) != count:
        raise RuntimeError("The radio returned an incomplete contact list. Try again.")
    return result.payload


def _contacts_matching(contacts, prefix):
    return [(key.lower(), contact) for key, contact in contacts.items()
            if isinstance(key, str) and PUBLIC_KEY.fullmatch(key) and key.lower().startswith(prefix)
            and isinstance(contact, dict)]


def _room_name(key, contact):
    return contact.get("adv_name") or f"Room {key[:12].upper()}"


def room_name_from_roster(contacts, key):
    matches = _contacts_matching(contacts, key[:12])
    if len(matches) > 1:
        raise ValueError("This room shares its key prefix with another saved contact.")
    if len(matches) != 1 or matches[0][0] != key or matches[0][1].get("type") != ROOM_TYPE:
        raise ValueError("Choose a saved MeshCore room server.")
    return _room_name(*matches[0])


async def validated_room_name(device, key, roster=None):
    # Login uses the full key. Known prefix collisions still make replies or
    # posts ambiguous, so reject them without downloading the entire directory.
    known = {**(roster or {}), **device.contacts, **getattr(device, "pending_contacts", {})}
    if any(candidate != key for candidate, _ in _contacts_matching(known, key[:12])):
        raise ValueError("This room shares its key prefix with another saved contact.")
    try:
        result = await asyncio.wait_for(device.commands.get_contact_by_key(bytes.fromhex(key)), SEND_TIMEOUT)
    except TimeoutError:
        raise RuntimeError("The radio could not verify the selected room. Try joining again.") from None
    details = result.payload if result is not None and isinstance(result.payload, dict) else {}
    if result is not None and result.type == EventType.ERROR:
        error = details.get("error_code")
        if error == 2:  # This key is no longer saved.
            raise ValueError("Choose a saved MeshCore room server.")
        if error == 1 or not details:  # Older firmware can return a bare error for an unsupported command.
            return room_name_from_roster(await read_room_contacts(device), key)
    if result is None or result.type != EventType.NEXT_CONTACT or details.get("public_key") != key:
        raise RuntimeError("The radio could not verify the selected room. Try again.")
    if details.get("type") != ROOM_TYPE:
        raise ValueError("Choose a saved MeshCore room server.")
    return _room_name(key, details)


def _can_post(payload):
    acl = payload.get("acl_permissions")
    if type(acl) is int:
        return (acl & 3) in {2, 3}
    flags = payload.get("permissions")
    if type(flags) is int:
        if flags & 2:
            return False
        if flags & 1:
            return True
    return None


def _is_admin(payload):
    acl = payload.get("acl_permissions")
    if type(acl) is int:
        return (acl & 3) == 3
    flags = payload.get("permissions")
    return payload.get("is_admin") is True or (type(flags) is int and bool(flags & 1))


async def join_room(device, key, password, *, room_name):
    reply = asyncio.get_running_loop().create_future()

    def collect(event):
        if not reply.done() and event.payload.get("pubkey_prefix") == key[:12]:
            reply.set_result(event)

    subscriptions = [device.subscribe(event_type, collect, attribute_filters={"pubkey_prefix": key[:12]})
                     for event_type in (EventType.LOGIN_SUCCESS, EventType.LOGIN_FAILED)]
    try:
        guard = _sending_password.set(True)
        try:
            sent = await asyncio.wait_for(device.commands.send_login(bytes.fromhex(key), password), SEND_TIMEOUT)
        except Exception:
            # Neither an SDK exception nor a raw event from a secret-bearing command is suitable to return.
            raise RuntimeError("The radio could not send the room login request.") from None
        finally:
            _sending_password.reset(guard)
        if sent is None or sent.type != EventType.MSG_SENT:
            raise RuntimeError("The radio could not send the room login request.")
        estimate = sent.payload.get("suggested_timeout")
        timeout = max(8, estimate / 800 + 2) if type(estimate) is int and estimate >= 0 else 15
        try:
            event = await asyncio.wait_for(reply, min(timeout, LOGIN_REPLY_TIMEOUT))
        except TimeoutError:
            raise RuntimeError("The room server did not reply. Check its password and radio path.") from None
        if event.type == EventType.LOGIN_FAILED:
            raise ValueError("The room server rejected the login.")
        return RoomSession(_can_post(event.payload), room_name, is_admin=_is_admin(event.payload))
    finally:
        for subscription in subscriptions:
            device.unsubscribe(subscription)
        reply.cancel()


async def companion_clock(device):
    try:
        clock = await asyncio.wait_for(device.commands.get_time(), SEND_TIMEOUT)
    except TimeoutError:
        clock = None
    now = clock.payload.get("time") if clock is not None and clock.type == EventType.CURRENT_TIME else None
    if type(now) is not int or not 0 <= now < 0xffffffff:
        raise RuntimeError("The radio did not return its clock. Read the radio settings and try again.")
    return now


async def room_post_timestamp(device, key, session):
    if not session.cli_clock:
        return max(await companion_clock(device), session.last_timestamp) + 1
    # CLI writes use the companion's unique clock, which can run ahead of its RTC.
    # A status request allocates a tag from that same clock and returns it locally.
    # The room tracks status requests separately from texts and CLI commands.
    try:
        sent = await asyncio.wait_for(device.commands.send_statusreq(bytes.fromhex(key)), SEND_TIMEOUT)
    except TimeoutError:
        sent = None
    tag = sent.payload.get("expected_ack") if sent is not None and sent.type == EventType.MSG_SENT else None
    timestamp = int.from_bytes(tag, "little") if isinstance(tag, bytes) and len(tag) == 4 else 0
    if timestamp <= session.last_timestamp:
        raise RuntimeError("The radio could not synchronize the next room message. Wait a moment and try again.")
    return timestamp


async def post_to_room(device, key, text, session):
    # An equal timestamp can be acknowledged as a retry without storing the post.
    timestamp = await room_post_timestamp(device, key, session)
    if timestamp > 0xffffffff:
        raise RuntimeError("The radio clock is outside the supported range.")
    try:
        reply = await asyncio.wait_for(device.commands.send_msg_with_retry(
            bytes.fromhex(key), text, timestamp=timestamp, max_attempts=1, min_timeout=8), POST_ACK_TIMEOUT)
    except TimeoutError:
        reply = None
    if reply is None or reply.type != EventType.MSG_SENT:
        raise RoomPostUnconfirmed(
            "The room server did not acknowledge the post. It may have received it. Check the room before sending again."
        )
    return replace(session, last_timestamp=timestamp, cli_clock=False)


async def room_post_fields(device, data, sessions):
    # Only the room post format carries the original author's 4-byte key
    # prefix in the SDK field called "signature". Its envelope is the server.
    if data.get("txt_type") != TxtType.SIGNED_PLAIN.value:
        return {}
    prefix, author = data.get("pubkey_prefix"), data.get("signature")
    if not isinstance(prefix, str) or CONTACT_PREFIX.fullmatch(prefix) is None:
        return {}
    if not isinstance(author, str) or AUTHOR_PREFIX.fullmatch(author) is None:
        return {}
    # A one-contact lookup verifies the room at login without populating the SDK's bulk contact cache.
    joined = {key: {"type": ROOM_TYPE, "adv_name": session.room_name} for key, session in sessions.items()}
    contacts = {**joined, **getattr(device, "contacts", {})}
    matches = _contacts_matching(contacts, prefix.lower())
    if not matches:
        try:
            matches = _contacts_matching(await read_room_contacts(device, timeout=CONTACT_TIMEOUT), prefix.lower())
        except (OSError, RuntimeError):
            # Keep the dequeued text even if we could not identify its room.
            return {}
    if len(matches) != 1 or matches[0][1].get("type") != ROOM_TYPE:
        return {}
    key, contact = matches[0]
    return {"room_key": key, "room_name": _room_name(key, contact), "room_author": author.lower()}
