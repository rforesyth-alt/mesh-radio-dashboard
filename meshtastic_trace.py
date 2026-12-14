# SPDX-License-Identifier: GPL-3.0-only
"""One explicit Meshtastic trace using the connected radio."""

import re
from threading import Event, Lock
from time import monotonic

from meshtastic.protobuf import mesh_pb2, portnums_pb2
from meshtastic.stream_interface import START1, START2

from meshtastic_radio import received_hops


TRACE_TIMEOUT = 40
BROADCAST = 0xFFFFFFFF
UNKNOWN_SNR = -128


def _send(interface, transport, frame):
    # The pinned SDK's sendData can wait indefinitely for a full TX queue and leave a packet queued after a
    # timeout. Send one frame only. BLE's transport still uses the dashboard's bounded GATT write and lock.
    if transport != "usb":
        interface._sendToRadioImpl(frame)
        return
    # Match the pinned SDK's StreamInterface framing and single pyserial write. Its extra flush can wait
    # indefinitely. SerialInterface opens this stream with write_timeout=0.
    stream = interface.stream
    if stream is None:
        raise RuntimeError("The USB radio disconnected before sending the trace.")
    payload = frame.SerializeToString()
    raw = bytes((START1, START2)) + len(payload).to_bytes(2, "big") + payload
    if stream.write(raw) != len(raw):
        raise RuntimeError("The USB radio did not accept the full trace request.")


def _path(interface, relays, signals, *, endpoint, local):
    nodes = [*relays, endpoint]
    # Only aligned arrays tell us which receiving node measured a signal.
    signals = signals if len(signals) == len(nodes) else [UNKNOWN_SNR] * len(nodes)
    result = []
    for number, signal in zip(nodes, signals):
        snr = signal / 4 if UNKNOWN_SNR < signal <= 127 else None
        if number in (0, BROADCAST):
            result.append({"id": None, "label": "Unknown relay", "snr": snr})
            continue
        node_id = f"!{number:08x}"
        node = (interface.nodesByNum or {}).get(number, {})
        user = node.get("user") or {}
        label = user.get("longName") or user.get("shortName") or ("Local radio" if number == local else node_id)
        result.append({"id": "self" if number == local else node_id, "label": label, "snr": snr})
    return result


def trace_meshtastic(device, destination_id, *, cancel=None):
    """Return radio-reported hops in wire order, excluding the starting node in each direction."""
    if not isinstance(destination_id, str) or not re.fullmatch(r"![0-9a-fA-F]{8}", destination_id):
        raise ValueError("Choose a Meshtastic destination with a full node ID.")
    destination = int(destination_id[1:], 16)
    interface = device.interface
    local = getattr(interface.myInfo, "my_node_num", 0)
    if destination in (0, local, BROADCAST):
        raise ValueError("Choose another Meshtastic node for the trace.")
    if not local or not device.is_connected:
        raise RuntimeError("Connect the radio before tracing a path.")
    if cancel is not None and cancel.is_set():
        raise RuntimeError("The trace was cancelled.")
    if not interface._queueHasFreeSpace():
        raise RuntimeError("The radio's send queue is full. Try tracing again shortly.")

    request_id = interface._generatePacketId()
    if not request_id or request_id in interface.responseHandlers:
        raise RuntimeError("The radio could not reserve a trace request. Try again shortly.")
    request = mesh_pb2.MeshPacket(id=request_id, to=destination, want_ack=True,
                                  hop_limit=interface.localNode.localConfig.lora.hop_limit,
                                  priority=mesh_pb2.MeshPacket.Priority.RELIABLE)
    # Channel zero and an empty RouteDiscovery are the normal traceroute request, as in the pinned SDK.
    request.decoded.CopyFrom(mesh_pb2.Data(portnum=portnums_pb2.PortNum.TRACEROUTE_APP, want_response=True))
    frame = mesh_pb2.ToRadio(packet=request)
    received, guard = Event(), Lock()
    reply, failure = None, None

    def on_response(packet):
        nonlocal reply, failure
        decoded = packet.get("decoded", {})
        sender = packet.get("from")
        correlated = packet.get("to") == local and decoded.get("requestId") == request_id
        with guard:
            if received.is_set():
                return
            if correlated and sender == destination and decoded.get("portnum") == "TRACEROUTE_APP":
                route = decoded.get("traceroute", {}).get("raw")
                if isinstance(route, mesh_pb2.RouteDiscovery):
                    reply = route, received_hops(packet)
                    received.set()
                    return
            if correlated and sender in (local, destination) and decoded.get("portnum") == "ROUTING_APP":
                reason = decoded.get("routing", {}).get("errorReason")
                if reason not in (None, "NONE", 0):
                    failure = reason
                    received.set()
                    return
            # The SDK pops its request-ID handler before dispatch. Keep waiting if the packet didn't match.
            interface._addResponseHandler(request_id, on_response)

    deadline = monotonic() + TRACE_TIMEOUT
    interface._addResponseHandler(request_id, on_response)
    try:
        _send(interface, device.transport, frame)
        while True:
            if cancel is not None and cancel.is_set():
                raise RuntimeError("The trace was cancelled.")
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise RuntimeError("The destination did not reply to the trace within the time limit.")
            if received.wait(min(0.25, remaining)):
                break
            if not device.is_connected:
                raise RuntimeError("The radio link dropped while waiting for the trace reply.")
    finally:
        with guard:
            received.set()
            interface.responseHandlers.pop(request_id, None)

    if failure is not None:
        raise RuntimeError(f"The radio reported a trace failure ({failure}).")
    route, return_hops = reply
    outbound = _path(interface, route.route, route.snr_towards, endpoint=destination, local=local)
    inbound = []
    # Don't draw a return route if the radio's hop count shows that some relay positions are missing.
    if route.route_back and return_hops in (None, len(route.route_back)):
        inbound = _path(interface, route.route_back, route.snr_back, endpoint=local, local=local)
    elif return_hops == 0 and len(route.snr_back) == 1:
        inbound = _path(interface, (), route.snr_back, endpoint=local, local=local)
    return outbound, inbound
