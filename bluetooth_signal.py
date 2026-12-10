# SPDX-License-Identifier: GPL-3.0-only
"""Recent signal readings from Bluetooth radio advertisements."""

import asyncio
from time import monotonic, time


SCAN_INTERVAL = 60
SIGNAL_MAX_AGE = 300
RADIO_SERVICES = {
    "6e400001-b5a3-f393-e0a9-e50e24dcca9e": "meshcore",
    "6ba1b218-15a8-461f-9fa8-5dcae273eafd": "meshtastic",
}


def bluetooth_radio(device, advertisement):
    label = advertisement.local_name or device.name or ""
    protocol = next((RADIO_SERVICES[uuid.lower()] for uuid in advertisement.service_uuids
                     if uuid.lower() in RADIO_SERVICES), None)
    if not protocol:
        protocol = next((name for name in ("meshcore", "meshtastic") if name in label.lower()), None)
    return label, protocol


def advertisement_rssi(advertisement):
    value = getattr(advertisement, "rssi", None)
    # 127 is Bluetooth's "RSSI unavailable" value.
    return value if type(value) is int and -127 <= value <= 20 else None


class BluetoothSignals:
    def __init__(self):
        self.samples = {}
        self.scan_task = None
        self.next_scan = 0.0

    def latest(self, address):
        sample = self.samples.get(address.upper())
        if sample is None or monotonic() - sample[0] >= SIGNAL_MAX_AGE:
            return {}
        _, observed_at, rssi = sample
        return {"ble_rssi": rssi, "ble_rssi_at": observed_at}

    def _start_scan(self, scanner):
        if self.scan_task is None or self.scan_task.done():
            self.next_scan = monotonic() + SCAN_INTERVAL
            self.scan_task = asyncio.create_task(scanner.discover(timeout=5, return_adv=True))
        return self.scan_task

    async def scan(self, scanner, addresses=()):
        return await self._collect(self._start_scan(scanner), addresses)

    async def _collect(self, task, addresses):
        found = await asyncio.shield(task)
        now, observed_at = monotonic(), int(time() * 1000)
        self.samples = {address: sample for address, sample in self.samples.items() if now - sample[0] < SIGNAL_MAX_AGE}
        for device, advertisement in found.values():
            address = device.address.upper()
            rssi = advertisement_rssi(advertisement)
            if rssi is not None and (address in addresses or bluetooth_radio(device, advertisement)[1]):
                self.samples[address] = (now, observed_at, rssi)
        return found

    def sample_if_due(self, scanner, addresses):
        if addresses and monotonic() >= self.next_scan and (self.scan_task is None or self.scan_task.done()):
            asyncio.create_task(self._sample(self._start_scan(scanner), addresses))

    async def _sample(self, task, addresses):
        try:
            await self._collect(task, addresses)
        except Exception:
            # Signal sampling is optional and must not change radio connection status.
            pass

    async def wait_for_scan(self):
        if self.scan_task is not None and not self.scan_task.done():
            await asyncio.wait([self.scan_task], timeout=6)
