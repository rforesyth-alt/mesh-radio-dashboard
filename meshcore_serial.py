# SPDX-License-Identifier: GPL-3.0-only
"""Open Windows CH340 MeshCore ports without asserting the board's reset lines."""

import asyncio
import sys

import serial
import serial_asyncio_fast
from meshcore import MeshCore
from meshcore.events import EventType
from meshcore.serial_cx import SerialConnection
from serial.tools import list_ports


CH340_PORTS = {(0x1A86, 0x7522), (0x1A86, 0x7523)}


def uses_ch340(address):
    return any(port.device.upper() == address.upper() and (port.vid, port.pid) in CH340_PORTS
               for port in list_ports.comports())


class DashboardMeshCoreSerial(SerialConnection):
    def __init__(self, address):
        super().__init__(address, baudrate=115200)
        self._closed = asyncio.Event()
        self._closed.set()

    class MCSerialClientProtocol(SerialConnection.MCSerialClientProtocol):
        def connection_lost(self, exc):
            super().connection_lost(exc)
            self.cx.transport = None
            self.cx._closed.set()

    async def connect(self, timeout=10):
        self._connected_event.clear()
        port = serial.Serial(port=None, baudrate=self.baudrate, timeout=0, write_timeout=0)
        # Set both controls before open(), so the driver never gets an initial request to assert them.
        port.dtr = False
        port.rts = False
        port.port = self.port
        opening = asyncio.create_task(asyncio.to_thread(port.open))
        try:
            await asyncio.shield(opening)
            self.transport, _ = await serial_asyncio_fast.connection_for_serial(
                asyncio.get_running_loop(), lambda: self.MCSerialClientProtocol(self), port,
            )
            self._closed.clear()
            await asyncio.wait_for(self._connected_event.wait(), timeout)
            if self.transport is None or self.transport.is_closing():
                raise ConnectionError(f"The MeshCore radio disconnected while opening {self.port}.")
        except BaseException:
            if self.transport is None:
                # A cancelled await cannot stop a driver open already running in a worker thread.
                await asyncio.gather(opening, return_exceptions=True)
                await asyncio.to_thread(port.close)
            else:
                await self.disconnect()
            raise
        return self.port

    async def disconnect(self):
        if self.transport is not None and not self.transport.is_closing():
            self.transport.abort()
        await self._closed.wait()


async def connect_meshcore_serial(address):
    if sys.platform != "win32" or not await asyncio.to_thread(uses_ch340, address):
        # Preserve the SDK's serial behavior for other hardware, including native USB CDC devices.
        return await MeshCore.create_serial(address, default_timeout=4)

    radio = MeshCore(DashboardMeshCoreSerial(address), default_timeout=4)
    # Use the SDK's application-start handshake without its serial factory's DTR-toggle retries.
    reply = await radio.connect()
    if reply is not None and reply.type == EventType.SELF_INFO and radio.is_connected:
        return radio
    await radio.disconnect()
    raise ConnectionError(f"{address} opened, but no MeshCore Companion replied. Check that the radio is in USB "
                          "companion mode and its dashboard profile matches the firmware.")
