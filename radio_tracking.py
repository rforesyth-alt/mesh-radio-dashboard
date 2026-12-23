# SPDX-License-Identifier: GPL-3.0-only
"""Normalize received position reports without keeping raw packet payloads."""

from copy import deepcopy
import hashlib
from threading import Lock
from math import isfinite
import re
from struct import unpack_from

from meshtastic.protobuf import config_pb2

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


def meshcore_tracker_observation(raw_advert, expected_key, received_at):
    """Return the signed identity, optional position, role and name from a MeshCore advert."""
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
    role = flags & 0x0f
    name = payload[required:].decode("utf-8", "replace").strip("\x00 ")[:80] if flags & 0x80 else None
    if not has_location:
        return tracker_id, None, role, name
    latitude, longitude = unpack_from("<ii", payload, 101)
    if (latitude, longitude) == (0, 0):
        return tracker_id, None, role, name
    point = _coordinates(latitude / 1_000_000, longitude / 1_000_000)
    if point is None:
        return None
    timestamp = int.from_bytes(payload[32:36], "little")
    # The sender signs the advert time. A separate GPS fix time is not part of the advert.
    point.update(report_id=hashlib.sha256(payload).hexdigest(),
                 timestamp=min(timestamp, received_at) if _reported_time(timestamp, received_at) else received_at,
                 received_at=received_at, source="meshcore_advert", fix_time_known=False)
    return tracker_id, point, role, name


def meshcore_position_report(raw_advert, expected_key, received_at):
    """Return a verified tracker and its optional position, or None for an invalid advert."""
    observation = meshcore_tracker_observation(raw_advert, expected_key, received_at)
    return observation[:2] if observation else None


def meshtastic_discovery_role(value):
    """Normalize both numeric protobuf roles and the SDK's symbolic names."""
    roles = config_pb2.Config.DeviceConfig.Role
    try:
        name = roles.Name(value) if type(value) is int else value if isinstance(value, str) else None
        if name not in roles.keys():
            return None
    except ValueError:
        return None
    return {"TAK": "TAK", "TAK_TRACKER": "TAK tracker"}.get(name, name.replace("_", " ").title())


def tracker_discovery_kind(protocol, role):
    if protocol == "meshtastic" and role in ("Tracker", "TAK tracker"):
        return "tracker"
    if protocol == "meshcore" and role == "Sensor":
        return "possible_tracker"
    return "other" if role else "unknown"


class TrackerDiscovery:
    """Keep only recent candidate identities and their latest observation in memory."""

    def __init__(self, *, retention=86400, limit=500):
        self.retention = retention
        self.limit = limit
        self._nodes = {}
        self._lock = Lock()

    def observe(self, tracker, receiver, heard, *, point=None, role=None, label=None, reason=None,
                battery_percent=None, battery_v=None, cached=False, role_cached=None):
        with self._lock:
            node = self._nodes.get(tracker)
            if node is None:
                if not reason and not role:
                    return
                protocol, node_id = tracker.split(':', 1)
                node = {'id': tracker, 'protocol': protocol, 'node_id': node_id, 'label': node_id[:12],
                        'last_heard': 0, 'latest': None, 'receivers': [], 'reason': reason or 'Reported role',
                        'cached': cached, 'classification': 'unknown'}
                self._nodes[tracker] = node
            if isinstance(label, str) and label.strip() and (heard >= node['last_heard'] or node['label'] == node['node_id'][:12]):
                node['label'] = label.strip()[:80]
            if heard >= node['last_heard']:
                node['last_heard'] = heard
            # Position/telemetry packets can include an old identity from the radio cache.
            # Do not let that overwrite a role explicitly received over the air.
            role_cached = cached if role_cached is None else role_cached
            previous_role = node.get('role')
            role_accepted = role and (previous_role is None or
                                     (not role_cached, heard) >= (not node['role_cached'], node['role_at']))
            if role_accepted:
                node.update(role=role, role_at=heard, role_cached=role_cached,
                            classification=tracker_discovery_kind(node['protocol'], role))
                if previous_role and previous_role != role:
                    node['reason'] = reason or 'Reported role'
            if reason and (not cached or node['cached']) and (not role or role_accepted or point is not None):
                node['reason'] = reason
            if not cached:
                node['cached'] = False
            if receiver not in node['receivers']:
                node['receivers'].append(receiver)
            if point is not None:
                previous = node['latest']
                # A cache entry can use a node's last-heard time as an estimate.
                # Preserve a live report until another live report supersedes it.
                if previous is None or (not cached, point['timestamp']) > (previous['source'] != 'cached', previous['timestamp']):
                    node['latest'] = {**point, 'receiver': receiver}
            for field, value, valid in (
                ('battery_percent', battery_percent, type(battery_percent) is int and 0 <= battery_percent <= 100),
                ('battery_v', battery_v, _number(battery_v) and 0 < battery_v <= 100),
            ):
                if valid and heard >= node.get(field + '_at', 0):
                    node[field] = value
                    node[field + '_at'] = heard
            if len(self._nodes) > self.limit:
                oldest = min(self._nodes, key=lambda key: (
                    self._nodes[key]['classification'] == 'tracker',
                    self._nodes[key]['classification'] == 'possible_tracker',
                    self._nodes[key]['last_heard']))
                del self._nodes[oldest]

    def snapshot(self, now, watched=()):
        with self._lock:
            expired = [key for key, node in self._nodes.items() if now - node['last_heard'] > self.retention]
            for key in expired:
                del self._nodes[key]
            return deepcopy(sorted((node for key, node in self._nodes.items() if key not in watched and
                                    (node['latest'] is not None or node['classification'] in ('tracker', 'possible_tracker'))),
                                   key=lambda node: (-node['last_heard'], node['id'])))

    def get(self, tracker, now):
        return next((node for node in self.snapshot(now) if node['id'] == tracker), None)
