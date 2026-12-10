# SPDX-License-Identifier: GPL-3.0-only
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import support  # noqa: F401
import bluetooth_signal


def broadcast(address, rssi, *, name="", services=()):
    device = SimpleNamespace(address=address, name=name)
    advertisement = SimpleNamespace(local_name=None, service_uuids=services, rssi=rssi)
    return address, (device, advertisement)


class BluetoothSignalTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_radios_with_valid_measurements_are_reported(self):
        signals = bluetooth_signal.BluetoothSignals()
        devices = dict((
            broadcast("AA", -62, name="MeshCore One"),
            broadcast("bb", -70),
            broadcast("CC", -63, name="Headphones"),
            broadcast("DD", 127, name="Meshtastic Other"),
            broadcast("EE", -66, services=(next(iter(bluetooth_signal.RADIO_SERVICES)).upper(),)),
        ))
        scanner = SimpleNamespace(discover=AsyncMock(return_value=devices))
        with patch.object(bluetooth_signal, "monotonic", return_value=100), \
                patch.object(bluetooth_signal, "time", return_value=1700000000):
            self.assertEqual(await signals.scan(scanner, {"BB"}), devices)
            self.assertEqual(signals.latest("aa"), {"ble_rssi": -62, "ble_rssi_at": 1700000000000})
            self.assertEqual(signals.latest("BB")["ble_rssi"], -70)
            self.assertEqual(signals.latest("ee")["ble_rssi"], -66)
            self.assertEqual(signals.latest("CC"), {})
            self.assertEqual(signals.latest("DD"), {})
        with patch.object(bluetooth_signal, "monotonic", return_value=401):
            self.assertEqual(signals.latest("AA"), {})

    async def test_discovery_shares_a_background_scan_and_throttles_repeats(self):
        signals = bluetooth_signal.BluetoothSignals()
        started = asyncio.Event()
        done = asyncio.Event()

        async def discover(**options):
            started.set()
            await done.wait()
            return dict([broadcast("AA", -57, name="MeshCore One")])

        scanner = SimpleNamespace(discover=AsyncMock(side_effect=discover))
        with patch.object(bluetooth_signal, "monotonic", return_value=100):
            signals.sample_if_due(scanner, {"AA"})
            await started.wait()
            user_discovery = asyncio.create_task(signals.scan(scanner))
            await asyncio.sleep(0)
            done.set()
            await user_discovery
            signals.sample_if_due(scanner, {"AA"})
            scanner.discover.assert_awaited_once_with(timeout=5, return_adv=True)
            self.assertEqual(signals.latest("AA")["ble_rssi"], -57)


if __name__ == "__main__":
    unittest.main()
