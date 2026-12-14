# SPDX-License-Identifier: GPL-3.0-only
"""Bounded packet metadata and radio diagnostics for each connected radio."""

from base64 import b64decode
from binascii import Error as Base64Error
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import count
import json
import logging
from logging.handlers import RotatingFileHandler
from math import isfinite
from os import getpid
import re
from threading import Lock
from time import time_ns


SAMPLE_INTERVAL_MS = 5_000
HISTORY_MS = 15 * 60_000
MAX_RADIOS = 16
PACKET_LIMIT = 600
SAMPLE_LIMIT = HISTORY_MS // SAMPLE_INTERVAL_MS + 1
MAX_AIRTIME_GAP_MS = 60_000
PACKET_FIELDS = ("type", "rssi", "snr", "bytes", "from", "to", "hops", "route")
MESHCORE_TYPES = ("Request", "Response", "Direct message", "ACK", "Advert", "Channel message",
                  "Channel data", "Anonymous request", "Path", "Trace", "Multipart", "Control")
MESHCORE_ROUTES = ("Scoped flood", "Flood", "Direct", "Scoped direct")
LORA_ROUTES = {"TRANSPORT_LORA": "LoRa", "TRANSPORT_LORA_ALT1": "LoRa Alt 1",
               "TRANSPORT_LORA_ALT2": "LoRa Alt 2", "TRANSPORT_LORA_ALT3": "LoRa Alt 3"}
INBOX_FRAMES = {7: "contact_message", 8: "channel_message", 10: "no_more_messages",
                16: "contact_message", 17: "channel_message", 27: "channel_data", 0x83: "messages_waiting"}
INBOX_ERRORS = {"no_event_received", "timeout", "parse_error"}


class MeshCoreInboxLog:
    """Capture the local inbox handoff without logging frames, contacts, or message contents."""

    def __init__(self, path):
        self.logger = logging.Logger("meshcore-inbox", level=logging.INFO)
        self.handler = RotatingFileHandler(path, maxBytes=1024 * 1024, backupCount=2,
                                           encoding="utf-8", delay=True)
        self.logger.addHandler(self.handler)
        self.sequence = count(1)
        self.checks = {}

    def close(self):
        self.logger.removeHandler(self.handler)
        self.handler.close()

    def record(self, key, stage, **metadata):
        check, source = self.checks.get(key, (None, None))
        row = {"time": _clock_ms(None), "pid": getpid(), "radio": ":".join(key),
               "check": check, "source": source, "stage": stage, **metadata}
        self.logger.info(json.dumps(row))

    @contextmanager
    def checking(self, key, source):
        self.checks[key] = (next(self.sequence), source)
        try:
            self.record(key, "check_started")
            yield
        finally:
            self.checks.pop(key, None)

    def frame(self, key, data):
        code = data[0] if data else None
        kind = INBOX_FRAMES.get(code)
        if code in (None, 1) and key in self.checks:
            kind = "empty_frame" if code is None else "radio_error"
        if kind is not None:
            self.record(key, "transport_frame", kind=kind, code=code, size=len(data))

    def reply(self, key, result):
        result = result if isinstance(result, dict) else {}
        event = result.get("event")
        metadata = {"event": event}
        if event == "command_error":
            fields = result.get("data") or {}
            reason = fields.get("reason")
            metadata["reason"] = reason if isinstance(reason, str) and reason in INBOX_ERRORS else "command_error"
            for field in ("error_code", "packet_type"):
                if type(value := fields.get(field)) is int:
                    metadata[field] = value
        self.record(key, "sdk_reply", **metadata)


class MeshCoreInboxReader:
    """Observe frame headers before the SDK decodes them on either MeshCore transport."""

    def __init__(self, reader, log, key):
        self.reader = reader
        self.log = log
        self.key = key

    async def handle_rx(self, data):
        self.log.frame(self.key, data)
        await self.reader.handle_rx(data)


def _number(value):
    return type(value) is int or (type(value) is float and isfinite(value))


def _integer_in(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def _signal_fields(rssi, snr):
    result = {}
    if _number(rssi) and -200 <= rssi < 0:
        result["rssi"] = rssi
    if _number(snr):
        result["snr"] = snr
    return result


def meshcore_packet(payload):
    """Keep only the RF measurements and packet header fields from RX_LOG_DATA."""
    if not isinstance(payload, dict):
        return None
    kind, route = payload.get("payload_type"), payload.get("route_type")
    size, hops = payload.get("payload_length"), payload.get("path_len")
    result = _signal_fields(payload.get("rssi"), payload.get("snr"))
    if _integer_in(size, 1, 255):
        result["bytes"] = size
    if _integer_in(route, 0, len(MESHCORE_ROUTES) - 1):
        result["route"] = MESHCORE_ROUTES[route]
        # A flood collects repeater hashes. A direct route carries the remaining path.
        if route in (0, 1) and _integer_in(hops, 0, 63):
            result["hops"] = hops
    advert_key = payload.get("adv_key")
    if kind == 4 and isinstance(advert_key, str) and re.fullmatch(r"[0-9a-fA-F]{64}", advert_key):
        result["from"] = advert_key[:12].lower()
    if not result:
        return None
    result["type"] = MESHCORE_TYPES[kind] if _integer_in(kind, 0, len(MESHCORE_TYPES) - 1) else "Unknown"
    return result


def _meshtastic_payload_size(packet, decoded):
    if decoded is not None:
        data = decoded.get("payload")
    else:
        data = packet.get("encrypted", getattr(packet.get("raw"), "encrypted", None))
        if isinstance(data, str) and len(data) <= 512:
            # MessageToDict encodes encrypted protobuf bytes as base64.
            try:
                data = b64decode(data, validate=True)
            except (Base64Error, ValueError):
                return None
    return len(data) if isinstance(data, (bytes, bytearray)) else None


def meshtastic_packet(packet):
    """Keep received LoRa metadata, including the payload's length when provided."""
    if not isinstance(packet, dict) or packet.get("viaMqtt"):
        return None
    transport = packet.get("transportMechanism", "TRANSPORT_LORA")
    sender = packet.get("from")
    if not isinstance(transport, str) or transport not in LORA_ROUTES or not _integer_in(sender, 1, 0xfffffffe):
        return None
    decoded = packet.get("decoded")
    decoded = decoded if isinstance(decoded, dict) else None
    port = decoded.get("portnum") if decoded is not None else None
    result = {"type": "Encrypted" if packet.get("encrypted") else "Unknown",
              "from": f"!{sender:08x}", "route": LORA_ROUTES[transport],
              **_signal_fields(packet.get("rxRssi"), packet.get("rxSnr"))}
    if isinstance(port, str) and re.fullmatch(r"[A-Z0-9_]{1,40}", port):
        result["type"] = port.removesuffix("_APP").replace("_", " ").title()
    destination = packet.get("to")
    if _integer_in(destination, 1, 0xffffffff):
        result["to"] = "Broadcast" if destination == 0xffffffff else f"!{destination:08x}"
    start, remaining = packet.get("hopStart", 0), packet.get("hopLimit", 0)
    if _integer_in(start, 0, 7) and _integer_in(remaining, 0, start) and (start or "bitfield" in (decoded or {})):
        result["hops"] = start - remaining
    size = _meshtastic_payload_size(packet, decoded)
    if size is not None:
        result["bytes"] = size
    return result


def _clock_ms(now):
    return time_ns() // 1_000_000 if now is None else now


@dataclass
class _RadioHistory:
    packets: deque = field(default_factory=lambda: deque(maxlen=PACKET_LIMIT))
    samples: deque = field(default_factory=lambda: deque(maxlen=SAMPLE_LIMIT))
    last_read: int | None = None
    airtime_baseline: dict = field(default_factory=dict)


class RadioDiagnostics:
    """Keep a rolling, in-memory diagnostic window. Optional clocks use epoch milliseconds."""

    def __init__(self):
        self._radios = {}
        self._lock = Lock()

    def _history_for_recording(self, key):
        history = self._radios.pop(key, None)
        if history is None:
            if len(self._radios) >= MAX_RADIOS:
                self._radios.pop(next(iter(self._radios)))
            history = _RadioHistory()
        self._radios[key] = history
        return history

    def record_packet(self, key, packet, *, now=None):
        if not packet:
            return
        row = {field: packet[field] for field in PACKET_FIELDS if field in packet}
        with self._lock:
            self._history_for_recording(key).packets.append({"time": _clock_ms(now), **row})

    def sample_due(self, key, *, now=None):
        with self._lock:
            history = self._radios.get(key)
            previous = history.last_read if history is not None else None
            current = _clock_ms(now)
            return previous is None or current < previous or current - previous >= SAMPLE_INTERVAL_MS

    def record_sample(self, key, protocol, stats, *, now=None):
        with self._lock:
            history = self._history_for_recording(key)
            history.last_read = _clock_ms(now)
            sample = {"time": history.last_read}
            if protocol == "meshcore":
                noise = stats.get("noise_floor")
                if _number(noise) and -200 <= noise < 0:
                    sample["noise_floor"] = noise
                self._add_airtime(history, stats, sample)
            elif protocol == "meshtastic":
                for field_name, reading_name in (("tx_airtime", "tx_air_utilization"),
                                                 ("channel_use", "channel_utilization")):
                    value = stats.get(reading_name)
                    if _number(value) and 0 <= value <= 100:
                        sample[field_name] = value
            if len(sample) > 1:
                history.samples.append(sample)

    @staticmethod
    def _add_airtime(history, stats, sample):
        counter_names = (("tx_airtime", "tx_air_secs"), ("rx_airtime", "rx_air_secs"))
        values = {field: stats[field] for field in ("tx_air_secs", "rx_air_secs", "uptime_secs")
                  if _integer_in(stats.get(field), 0, 0xffffffff)}
        if not any(field in values for _, field in counter_names):
            return
        earlier = history.airtime_baseline
        history.airtime_baseline = {"time": sample["time"], **values}
        if not earlier:
            return
        elapsed_ms = sample["time"] - earlier["time"]
        if not 0 < elapsed_ms <= MAX_AIRTIME_GAP_MS:
            return
        if any(values[field] < earlier[field] for field in values.keys() & earlier.keys()):
            return  # The radio restarted or a counter rolled over.
        for label, field in counter_names:
            if field in values and field in earlier:
                difference = values[field] - earlier[field]
                # The firmware counters are in whole seconds. Allow their rounding at the interval edges.
                if difference * 1000 <= elapsed_ms + 1000:
                    sample[label] = min(100.0, difference * 100_000 / elapsed_ms)

    def snapshot(self, key, *, now=None):
        cutoff = _clock_ms(now) - HISTORY_MS
        with self._lock:
            history = self._radios.get(key)
            if history is None:
                return {"packets": [], "samples": []}
            return {"packets": [row.copy() for row in reversed(history.packets) if row["time"] >= cutoff],
                    "samples": [row.copy() for row in history.samples if row["time"] >= cutoff]}

    def forget(self, key):
        with self._lock:
            self._radios.pop(key, None)
