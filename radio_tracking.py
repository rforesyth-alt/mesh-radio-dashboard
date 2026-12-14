# SPDX-License-Identifier: GPL-3.0-only
"""Normalize received position reports without keeping raw packet payloads."""

import hashlib
from math import isfinite
import re
from struct import unpack_from

from meshcore_contacts import PUBLIC_KEY, verified_advert_payload
from radio_diagnostics import LORA_ROUTES


_MIN_TIMESTAMP = 946684800  # 2000-01-01. Invalid or uninitialized radio clocks can report 0.
_FUTURE_TOLERANCE = 120
_MESHCORE_PACKET = re.compile(r"(?:[0-9a-fA-F]{2}){103,202}")


def _number(value):
    return type(value) is int or (type(value) is float and isfinite(value))


def _coordinates(latitude, longitude):
    if not _number(latitude) or not _number(longitude):
        return None
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180 or (latitude, longitude) == (0, 0):
        return None
    return {"lat": float(latitude), "lon": float(longitude)}


def _reported_time(timestamp, received_at):
    return type(timestamp) is int and _MIN_TIMESTAMP <= timestamp <= received_at + _FUTURE_TOLERANCE


def meshtastic_tracker_id(packet):
    """Use the mesh sender's node number for packets actually heard over LoRa."""
    if not isinstance(packet, dict) or packet.get("viaMqtt"):
        return None
    transport = packet.get("transportMechanism", "TRANSPORT_LORA")
    if not isinstance(transport, str) or transport not in LORA_ROUTES:
        return None
    sender = packet.get("from")
    if type(sender) is int and 0 < sender < 0xffffffff:
        return f"meshtastic:!{sender:08x}"
    return None


def meshtastic_position_report(packet, received_at):
    tracker_id = meshtastic_tracker_id(packet)
    if tracker_id is None:
        return None
    decoded = packet.get("decoded")
    if not isinstance(decoded, dict) or decoded.get("portnum") != "POSITION_APP":
        return None
    position = decoded.get("position")
    if not isinstance(position, dict) or position.get("precisionBits") == 0:
        return None
    lat_i, lon_i = position.get("latitudeI"), position.get("longitudeI")
    if type(lat_i) is not int or type(lon_i) is not int:
        return None
    point = _coordinates(lat_i / 10_000_000, lon_i / 10_000_000)
    if point is None:
        return None

    timestamp = position.get("timestamp")
    known = _reported_time(timestamp, received_at)
    # A rebroadcast can have a new packet ID while still carrying exactly the same GPS fix.
    # When a GPS timestamp was omitted, the original packet ID is the reliable common value.
    report_key = ("fix", timestamp) if known else ("packet", packet.get("id"), position.get("seqNumber"))
    report_id = hashlib.sha256(repr((report_key, lat_i, lon_i)).encode()).hexdigest()
    point.update(report_id=report_id, timestamp=min(timestamp, received_at) if known else received_at,
                 received_at=received_at, source="meshtastic_position", fix_time_known=known)

    bits = position.get("precisionBits")
    if type(bits) is int and 0 < bits < 32:
        point["accuracy_m"] = round(2 ** (32 - bits) * 1e-7 * 111320 / 2)
    if type(altitude := position.get("altitude")) is int:
        point["altitude_m"] = altitude
    if type(speed := position.get("groundSpeed")) is int and speed >= 0:
        point["speed_mps"] = speed / 3.6
    return tracker_id, point


def meshcore_position_report(raw_advert, expected_key, received_at):
    """Return a verified tracker and its optional position, or None for an invalid advert."""
    if not isinstance(expected_key, str) or PUBLIC_KEY.fullmatch(expected_key) is None:
        return None
    if isinstance(raw_advert, str):
        encoded = raw_advert.removeprefix("meshcore://")
        if not _MESHCORE_PACKET.fullmatch(encoded):
            return None
        raw_advert = bytes.fromhex(encoded)
    if not isinstance(raw_advert, bytes):
        return None
    try:
        payload = verified_advert_payload(raw_advert)
    except ValueError:
        return None
    public_key = payload[:32].hex()
    if public_key != expected_key.lower():
        return None
    tracker_id = "meshcore:" + public_key
    flags = payload[100]
    has_location = bool(flags & 0x10)
    required = 101 + 8 * has_location + 2 * bool(flags & 0x20) + 2 * bool(flags & 0x40)
    if len(payload) < required:
        return None
    if not has_location:
        return tracker_id, None
    latitude, longitude = unpack_from("<ii", payload, 101)
    if (latitude, longitude) == (0, 0):
        return tracker_id, None
    point = _coordinates(latitude / 1_000_000, longitude / 1_000_000)
    if point is None:
        return None
    timestamp = int.from_bytes(payload[32:36], "little")
    # The sender signs the advert time. A separate GPS fix time is not part of the advert.
    point.update(report_id=hashlib.sha256(payload).hexdigest(),
                 timestamp=min(timestamp, received_at) if _reported_time(timestamp, received_at) else received_at,
                 received_at=received_at, source="meshcore_advert", fix_time_known=False)
    return tracker_id, point
