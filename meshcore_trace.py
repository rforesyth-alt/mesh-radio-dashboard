# SPDX-License-Identifier: GPL-3.0-only
"""Measure a round trip through a MeshCore repeater over a known route."""

import asyncio
from math import isfinite
import re
from secrets import randbits

from meshcore.events import EventType


CONTACT_TIMEOUT = 18
CONTACT_VERIFY_TIMEOUT = 5
TRACE_SEND_TIMEOUT = 6
TRACE_REPLY_TIMEOUT = 35
# MeshCore's TRACE receiver requires fewer than 64 recorded forwarding hops.
MAX_TRACE_HOPS = 63
REPEATER_TYPE = 2
PUBLIC_KEY = re.compile(r"[0-9a-fA-F]{64}")
PATH_HEX = re.compile(r"[0-9a-fA-F]*")


def _contact_index(contacts, direct_repeaters):
    by_key = {
        key.lower(): contact
        for key, contact in (contacts or {}).items()
        if isinstance(key, str) and PUBLIC_KEY.fullmatch(key) and isinstance(contact, dict)
    }
    direct = {key.lower() for key in direct_repeaters if isinstance(key, str) and PUBLIC_KEY.fullmatch(key)}
    by_hash = {2: {}, 4: {}}
    for key in by_key.keys() | direct:
        for size, index in by_hash.items():
            index.setdefault(key[:size], []).append(key)
    return by_key, by_hash, direct


def _contact_label(key, contact):
    name = contact.get("adv_name")
    return name.strip() if isinstance(name, str) and name.strip() else f"Node {key[:12].upper()}"


def _trace_path(destination, contact, by_hash, direct_repeaters):
    if contact is None or contact.get("type") != REPEATER_TYPE:
        raise ValueError("Choose a saved MeshCore repeater to trace.")
    count, mode = contact.get("out_path_len"), contact.get("out_path_hash_mode")
    raw_path = contact.get("out_path")
    if destination in direct_repeaters and (count is None or (type(count) is int and count == -1)):
        # A newly verified direct reply needs no relays. Use two bytes to distinguish nearby repeaters.
        count, mode, raw_path = 0, 1, ""
    if type(count) is not int or count < 0:
        raise ValueError("This repeater has no learned route. Scan for nearby repeaters or run path discovery in Contacts first.")
    if type(mode) is not int or mode not in (0, 1, 2):
        raise ValueError("The repeater's saved route has an invalid hash size.")
    if mode == 2 and count:
        raise ValueError("This route uses 3-byte hashes, which MeshCore trace packets do not support.")
    # A direct route has no relay hashes to preserve. In 3-byte mode use a 2-byte destination prefix.
    flags = min(mode, 1)
    hash_chars = (1 << flags) * 2
    if not isinstance(raw_path, str) or len(raw_path) != count * hash_chars or PATH_HEX.fullmatch(raw_path) is None:
        raise ValueError("The saved route is incomplete. Run path discovery in Contacts first.")
    if 2 * count + 1 > MAX_TRACE_HOPS:
        raise ValueError("This route is too long for a MeshCore round-trip trace.")
    destination_hash = destination[:hash_chars]
    if len(by_hash[hash_chars][destination_hash]) != 1:
        raise ValueError("This repeater shares its trace hash with another saved contact.")
    relays = [raw_path[i:i + hash_chars].lower() for i in range(0, len(raw_path), hash_chars)]
    # The destination forwards the trace toward the sender through the same relays in reverse order.
    return flags, count, [*relays, destination_hash, *reversed(relays)]


def meshcore_trace_targets(contacts, direct_repeaters=()):
    """List saved repeaters with usable paths, without sending over the mesh."""
    by_key, by_hash, direct = _contact_index(contacts, direct_repeaters)
    targets = []
    for key, contact in by_key.items():
        if contact.get("type") != REPEATER_TYPE:
            continue
        try:
            _trace_path(key, contact, by_hash, direct)
        except ValueError:
            continue
        targets.append({"id": key, "label": _contact_label(key, contact)})
    return sorted(targets, key=lambda target: (target["label"].casefold(), target["id"]))


def _matched_trace(payload, tag, auth_code, flags, hashes):
    if not isinstance(payload, dict):
        return None
    if (payload.get("tag"), payload.get("auth"), payload.get("flags")) != (tag, auth_code, flags):
        return None
    path = payload.get("path")
    if (payload.get("path_len") != len(hashes) or not isinstance(path, list) or len(path) != len(hashes) + 1
            or not all(isinstance(hop, dict) for hop in path)):
        return None
    return path if [hop.get("hash") for hop in path] == [*hashes, None] else None


def _snr(hop):
    value = hop.get("snr")
    return float(value) if type(value) in (int, float) and isfinite(value) else None


def _format_hop(hop, by_key, by_hash):
    hop_hash = hop["hash"]
    matches = by_hash.get(hop_hash, [])
    if len(matches) == 1:
        key = matches[0]
        return {"id": key, "label": _contact_label(key, by_key.get(key, {})), "snr": _snr(hop)}
    state = "Ambiguous" if matches else "Unknown"
    return {"id": None, "label": f"{state} hash {hop_hash.upper()}", "snr": _snr(hop)}


async def _read_trace_contacts(device, destination, contacts):
    if contacts is not None:
        # The caller has a recent complete roster from this connection. Revalidate only the selected contact.
        try:
            result = await asyncio.wait_for(device.commands.get_contact_by_key(bytes.fromhex(destination)),
                                            CONTACT_VERIFY_TIMEOUT)
        except TimeoutError:
            raise RuntimeError("The radio could not verify the selected repeater. Refresh the map and try again.") from None
        details = result.payload if result is not None and isinstance(result.payload, dict) else {}
        if result is not None and result.type == EventType.ERROR and details.get("error_code") == 2:
            raise ValueError("This repeater is no longer saved on the radio. Refresh the map to update the list.")
        if result is None or result.type != EventType.NEXT_CONTACT or details.get("public_key") != destination:
            raise RuntimeError("The radio could not verify the selected repeater. Refresh the map and try again.")
        return {**contacts, destination: details}

    try:
        result = await asyncio.wait_for(device.commands.get_contacts(), CONTACT_TIMEOUT)
    except TimeoutError:
        raise RuntimeError("The radio timed out reading its saved contacts.") from None
    if result is None or result.type != EventType.CONTACTS or not isinstance(result.payload, dict):
        raise RuntimeError("The radio did not return its saved contacts.")
    # The pinned SDK keeps the CONTACT_START count outside the CONTACTS event.
    reported_count = getattr(getattr(device, "_reader", None), "contact_nb", None)
    if reported_count is not None and reported_count != len(result.payload):
        raise RuntimeError("The radio returned an incomplete contact list. Refresh the map and try again.")
    return result.payload


async def trace_meshcore(device, destination_id, *, direct_repeaters=(), contacts=None):
    """Return measured hops, optionally reusing a recent complete roster from this connection."""
    if not isinstance(destination_id, str) or PUBLIC_KEY.fullmatch(destination_id) is None:
        raise ValueError("Choose a saved MeshCore repeater to trace.")
    destination = destination_id.lower()
    current = await _read_trace_contacts(device, destination, contacts)
    by_key, by_hash, direct = _contact_index(current, direct_repeaters)
    flags, relay_count, hashes = _trace_path(destination, by_key.get(destination), by_hash, direct)

    tag, auth_code = randbits(32) or 1, randbits(32) or 1
    reply = asyncio.get_running_loop().create_future()

    def collect(event):
        if not reply.done() and (path := _matched_trace(event.payload, tag, auth_code, flags, hashes)) is not None:
            reply.set_result(path)

    subscription = device.subscribe(EventType.TRACE_DATA, collect, attribute_filters={"tag": tag, "auth_code": auth_code})
    try:
        send = device.commands.send_trace(auth_code=auth_code, tag=tag, flags=flags, path=bytes.fromhex("".join(hashes)))
        try:
            sent = await asyncio.wait_for(send, TRACE_SEND_TIMEOUT)
        except TimeoutError:
            raise RuntimeError("The radio did not confirm the trace request.") from None
        if (sent is None or sent.type != EventType.MSG_SENT or not isinstance(sent.payload, dict)
                or sent.payload.get("expected_ack") != tag.to_bytes(4, "little")):
            raise RuntimeError("The radio did not confirm the trace request.")
        estimate = sent.payload.get("suggested_timeout")
        timeout = max(5, estimate / 1000 + 2) if type(estimate) is int and estimate > 0 else 15
        path = await asyncio.wait_for(reply, min(timeout, TRACE_REPLY_TIMEOUT))
    except TimeoutError:
        raise RuntimeError("The trace did not return. Check the repeater and its saved route.") from None
    finally:
        device.unsubscribe(subscription)
        reply.cancel()

    resolved = [_format_hop(hop, by_key, by_hash[(1 << flags) * 2]) for hop in path[:-1]]
    outbound = resolved[:relay_count + 1]
    inbound = [*resolved[relay_count + 1:], {"id": "self", "label": "This radio", "snr": _snr(path[-1])}]
    return outbound, inbound
