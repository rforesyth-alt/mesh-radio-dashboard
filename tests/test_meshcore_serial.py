# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the MeshCore serial handshake without opening a physical port."""

import asyncio
from threading import Event
from types import SimpleNamespace
import unittest
from unittest import mock

import support  # noqa: F401
import meshcore_serial


class Port:
    def __init__(self, port, **options):
        self.requested_port = port
        self.is_open = False
        self.opens = []
        self.closes = 0

    def open(self):
        self.opens.append((self.port, self.dtr, self.rts))
        self.is_open = True

    def close(self):
        self.closes += 1
        self.is_open = False


class Transport:
    def __init__(self, loop, protocol, port, reply):
        self.loop = loop
        self.protocol = protocol
        self.port = port
        self.reply = reply
        self.written = []
        self.closing = False
        loop.call_soon(protocol.connection_made, self)

    def write(self, frame):
        self.written.append(frame)
        if self.reply is not None:
            self.loop.call_soon(self.protocol.data_received, b"\x3e" + len(self.reply).to_bytes(2, "little") + self.reply)

    def is_closing(self):
        return self.closing

    def abort(self):
        self.closing = True
        self.loop.call_soon(self._finish)

    def _finish(self):
        self.port.close()
        self.protocol.connection_lost(None)


class MeshCoreSerialTest(unittest.IsolatedAsyncioTestCase):
    def fake_bridge(self, reply):
        async def attach(loop, protocol_factory, port):
            protocol = protocol_factory()
            transport = Transport(loop, protocol, port, reply)
            self.transports.append(transport)
            return transport, protocol

        self.transports = []
        self.enterContext(mock.patch.object(meshcore_serial.sys, "platform", "win32"))
        self.enterContext(mock.patch.object(meshcore_serial.serial, "Serial", Port))
        self.enterContext(mock.patch.object(meshcore_serial.list_ports, "comports", return_value=[
            SimpleNamespace(device="COM5", vid=0x1A86, pid=0x7522),
        ]))
        self.enterContext(mock.patch.object(meshcore_serial.serial_asyncio_fast, "connection_for_serial", attach))

    async def test_thinknode_opens_once_with_control_lines_inactive_and_completes_handshake(self):
        self.fake_bridge(b"\x05" + bytes(57) + b"ThinkNode M9")
        radio = await meshcore_serial.connect_meshcore_serial("COM5")
        self.addAsyncCleanup(radio.disconnect)
        transport, = self.transports
        self.assertTrue(radio.is_connected)
        self.assertIsNone(transport.port.requested_port)
        self.assertEqual(transport.port.opens, [("COM5", False, False)])
        self.assertEqual(transport.written, [b"\x3c\x0d\x00\x01\x03      mccli"])
        await radio.disconnect()
        self.assertFalse(transport.port.is_open)

    async def test_failed_handshake_releases_port_without_reset_retry(self):
        self.fake_bridge(b"\x01")
        with self.assertRaisesRegex(ConnectionError, "COM5 opened, but no MeshCore Companion replied"):
            await meshcore_serial.connect_meshcore_serial("COM5")
        transport, = self.transports
        self.assertEqual(transport.port.opens, [("COM5", False, False)])
        self.assertEqual(len(transport.written), 1)
        self.assertFalse(transport.port.is_open)

    async def test_serial_open_cancellation_waits_for_port_to_be_released(self):
        entered, release = Event(), Event()

        class SlowPort(Port):
            def open(self):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("The test did not release the serial open.")
                super().open()

        connection = meshcore_serial.DashboardMeshCoreSerial("COM5")
        port = SlowPort(None)
        self.enterContext(mock.patch.object(meshcore_serial.serial, "Serial", return_value=port))
        task = asyncio.create_task(connection.connect())
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            task.cancel()
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(port.opens, [("COM5", False, False)])
        self.assertFalse(port.is_open)
        self.assertEqual(port.closes, 1)

    async def test_transport_failure_closes_the_underlying_port(self):
        connection = meshcore_serial.DashboardMeshCoreSerial("COM5")
        port = Port(None)
        self.enterContext(mock.patch.object(meshcore_serial.serial, "Serial", return_value=port))
        self.enterContext(mock.patch.object(meshcore_serial.serial_asyncio_fast, "connection_for_serial",
                                            side_effect=OSError("Transport failed")))
        with self.assertRaisesRegex(OSError, "Transport failed"):
            await connection.connect()
        self.assertFalse(port.is_open)

    async def test_native_usb_and_posix_keep_the_sdk_serial_path(self):
        make = self.enterContext(mock.patch.object(meshcore_serial.MeshCore, "create_serial", autospec=True))
        with mock.patch.object(meshcore_serial.sys, "platform", "win32"), \
                mock.patch.object(meshcore_serial.list_ports, "comports", return_value=[
                    SimpleNamespace(device="COM4", vid=0x303A, pid=0x1001),
                ]):
            self.assertIs(await meshcore_serial.connect_meshcore_serial("COM4"), make.return_value)
            make.assert_awaited_once_with("COM4", default_timeout=4)
        make.reset_mock()
        with mock.patch.object(meshcore_serial.sys, "platform", "linux"), \
                mock.patch.object(meshcore_serial.list_ports, "comports") as ports:
            self.assertIs(await meshcore_serial.connect_meshcore_serial("/dev/pts/1"), make.return_value)
            make.assert_awaited_once_with("/dev/pts/1", default_timeout=4)
            ports.assert_not_called()
