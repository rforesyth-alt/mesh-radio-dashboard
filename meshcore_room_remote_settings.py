# SPDX-License-Identifier: GPL-3.0-only
"""Read and verify typed Room Server settings through an authorized mesh CLI."""

from meshcore_room_host import _confirmed, _LABELS, _radio_readback, _set_command, _value, _write_plan


_GET_COMMANDS = {"name": "get name", "allow_read_only": "get allow.read.only", "radio": "get radio"}
_EDITABLE = ("name", "allow_read_only")


class RoomCommandTimeout(TimeoutError):
    """The room server did not send a matching command reply in time."""


def _read_value(field, reply):
    if field == "radio":
        return _radio_readback(reply)
    value = _value(reply)
    if field == "allow_read_only":
        return {"on": True, "off": False}.get(value)
    if value and value.isprintable() and len(value.encode("utf-8")) <= 31:
        return value
    return None


async def read_remote_room_settings(command):
    """Return typed current values the Room Server reports over the mesh."""
    result = {"editable": []}
    warnings = []
    for field, query in _GET_COMMANDS.items():
        try:
            reply = await command(query)
        except RoomCommandTimeout:
            warnings.append(f"The room server timed out while reading its {_LABELS[field]}.")
            break
        except (OSError, RuntimeError):
            warnings.append(f"The mesh connection could not read the room server's {_LABELS[field]}.")
            break
        value = _read_value(field, reply)
        if value is None:
            warnings.append(f"The room server did not report its {_LABELS[field]}.")
            continue
        result[field] = value
        if field in _EDITABLE:
            result["editable"].append(field)
    if warnings:
        result["warnings"] = warnings
    if not _GET_COMMANDS.keys() & result.keys():
        result["error"] = "The room server did not return any settings over the mesh."
    return result


async def _save_field(command, field, value, result):
    """Verify one change and report the last known value if readback disagrees."""
    label = _LABELS[field]
    try:
        reply = await command(_set_command(field, value))
        if not _confirmed(field, value, reply):
            if reply is not None and reply.startswith(("Error", "unknown config:")):
                result["error"] = f"The room server rejected the {label} change."
            else:
                result.update(error=f"The room server did not confirm the {label} change.", unconfirmed=[field])
            return
        readback = _read_value(field, await command(_GET_COMMANDS[field]))
    except RoomCommandTimeout:
        result.update(error=f"The room server timed out while verifying the {label} change.", unconfirmed=[field])
        return
    except (OSError, RuntimeError):
        result.update(error=f"The mesh connection could not verify the {label} change.", unconfirmed=[field])
        return
    if readback is not None:
        result[field] = readback
    if readback != value:
        result.update(error=f"Room server readback did not verify the {label} change.", unconfirmed=[field])
        return
    result["applied"].append(field)


async def save_remote_room_settings(command, changes):
    """Write allowed mesh settings and stop if a change cannot be confirmed."""
    if not isinstance(changes, dict) or not changes or changes.keys() - set(_EDITABLE):
        raise ValueError("Choose a room name or read-only access to change over the mesh.")
    plan = _write_plan(changes)
    result = {"applied": [], "unconfirmed": []}
    for field, value in plan.items():
        await _save_field(command, field, value, result)
        if "error" in result:
            break
    return result
