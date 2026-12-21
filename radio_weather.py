# SPDX-License-Identifier: GPL-3.0-only
"""Normalize decoded radio telemetry into timestamped, unit-specific weather reports."""
import hashlib
import re
from math import isfinite

from meshcore.parsing import lpp_parse_readings
from radio_tracking import meshtastic_tracker_id

METRIC_LIMITS = {
    'temperature_c': (-100, 150), 'humidity_percent': (0, 100), 'pressure_hpa': (0, 2000),
    'wind_mps': (0, 200), 'wind_direction_deg': (0, 360), 'wind_gust_mps': (0, 200),
    'wind_lull_mps': (0, 200), 'rain_1h_mm': (0, 10000), 'rain_24h_mm': (0, 10000), 'rain_mm': (0, 10000),
    'battery_percent': (0, 100), 'battery_v': (0, 100),
}
ENVIRONMENT_FIELDS = frozenset(METRIC_LIMITS) - {'battery_percent', 'battery_v'}
MESHTASTIC_FIELDS = {
    'temperature': 'temperature_c', 'relativeHumidity': 'humidity_percent',
    'barometricPressure': 'pressure_hpa', 'windSpeed': 'wind_mps', 'windDirection': 'wind_direction_deg',
    'windGust': 'wind_gust_mps', 'windLull': 'wind_lull_mps', 'rainfall1h': 'rain_1h_mm',
    'rainfall24h': 'rain_24h_mm',
}
MESHCORE_FIELDS = {
    'temperature': 'temperature_c', 'humidity': 'humidity_percent', 'barometer': 'pressure_hpa',
    'voltage': 'battery_v', 'percentage': 'battery_percent', 'direction': 'wind_direction_deg',
    'rain': 'rain_mm', 'wind speed': 'wind_mps', 'wind direction': 'wind_direction_deg',
    'wind gust': 'wind_gust_mps', 'wind lull': 'wind_lull_mps', 'rainfall 1h': 'rain_1h_mm',
    'rainfall 24h': 'rain_24h_mm', 'battery percentage': 'battery_percent',
}


def valid_metrics(metrics):
    if not isinstance(metrics, dict):
        return {}
    result = {}
    for key, value in metrics.items():
        if key in METRIC_LIMITS and type(value) in (float, int):
            low, high = METRIC_LIMITS[key]
            if low <= value <= high and isfinite(value):
                result[key] = value
    return result


def report(node_id, metrics, received_at, timestamp=None, packet_id=None, label=None):
    metrics = valid_metrics(metrics)
    if not metrics:
        return None
    known = type(timestamp) is int and 946684800 <= timestamp <= received_at + 120
    stamp = min(timestamp, received_at) if known else received_at
    identity = (timestamp if known else packet_id if packet_id is not None else received_at, sorted(metrics.items()))
    return {'id': node_id, 'metrics': metrics, 'timestamp': stamp, 'received_at': received_at,
            'report_id': hashlib.sha256(repr(identity).encode()).hexdigest(),
            'label': label[:120] if isinstance(label, str) and label.strip() else None}


def meshtastic_weather_report(packet, received_at, label=None):
    node_id = meshtastic_tracker_id(packet)
    if not node_id:
        return None
    decoded = packet.get('decoded')
    if not isinstance(decoded, dict) or decoded.get('portnum') != 'TELEMETRY_APP':
        return None
    telemetry = decoded.get('telemetry')
    if not isinstance(telemetry, dict):
        return None
    environment = telemetry.get('environmentMetrics')
    device = telemetry.get('deviceMetrics')
    metrics = {target: environment.get(source) for source, target in MESHTASTIC_FIELDS.items()} if isinstance(environment, dict) else {}
    if isinstance(device, dict):
        metrics.update(battery_percent=device.get('batteryLevel'), battery_v=device.get('voltage'))
    return report(node_id, metrics, received_at, telemetry.get('time'), packet.get('id'), label)


# The SAR-compatible MeshCore weather extension uses unsigned two-byte LPP
# values. The locked SDK stops at unknown types and provides the undecoded tail.
# Decode these three known types and resume the SDK parser for other readings.
MESHCORE_WEATHER_EXTENSIONS = {129: ('wind speed', 100), 137: ('wind gust', 100), 139: ('rain', 10)}


def meshcore_weather_tail(encoded):
    if not isinstance(encoded, str) or len(encoded) > 1024:
        return []
    try:
        data = bytes.fromhex(encoded)
    except ValueError:
        return []
    readings = []
    while len(data) >= 2 and data[0]:
        extension = MESHCORE_WEATHER_EXTENSIONS.get(data[1])
        if extension:
            if len(data) < 4:
                break
            kind, scale = extension
            readings.append({'channel': data[0], 'type': kind, 'value': int.from_bytes(data[2:4], 'big') / scale})
            data = data[4:]
        else:
            try:
                decoded, remaining = lpp_parse_readings(data)
            except (BufferError, KeyError, ValueError):
                break
            readings.extend(decoded)
            if len(remaining) >= len(data):
                break
            data = remaining
    return readings


def meshcore_weather_report(key, payload, received_at, label=None):
    if not isinstance(key, str) or re.fullmatch(r'[0-9a-fA-F]{64}', key) is None or not isinstance(payload, dict):
        return None
    readings = payload.get('lpp')
    if not isinstance(readings, list):
        return None
    readings = readings + meshcore_weather_tail(payload.get('lpp_undecoded'))
    metrics = {}
    # Standard Cayenne LPP can repeat a measurement on multiple channels. Prefer the
    # lowest valid channel deterministically, and record voltage only on the node channel.
    for item in sorted((x for x in readings if isinstance(x, dict) and type(x.get('channel')) is int),
                       key=lambda x: x['channel']):
        kind = item.get('type')
        if not isinstance(kind, str) or kind not in MESHCORE_FIELDS:
            continue
        field = MESHCORE_FIELDS[kind]
        if not 1 <= item['channel'] <= 255 or (field in ('battery_v', 'battery_percent') and item['channel'] != 1):
            continue
        value = valid_metrics({field: item.get('value')})
        if field in value:
            metrics.setdefault(field, value[field])
    return report('meshcore:' + key.lower(), metrics, received_at, payload.get('timestamp'), payload.get('tag'), label)
