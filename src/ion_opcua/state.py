"""How far the copy of the relay's event logs has come, kept in a small JSON file (sync_state.json).

The file holds the index of the next record to read from each of the relay's two event logs:

    {"events_idx": 120, "evepqi_idx": 37}

`events_idx` is the system event log and `evepqi_idx` the power-quality log. Earlier versions of the driver wrote
the same file with the same keys, so either version can carry on from a file the other wrote.
"""

from __future__ import annotations

import json
import os

from ion_lan import EventCursor

SYSTEM_KEY = "events_idx"
POWER_QUALITY_KEY = "evepqi_idx"


class StateError(ValueError):
    """The state file can't be read. The message names the file and says how to fix it."""


def load_cursor(path: str) -> EventCursor | None:
    """The cursor saved in `path`, or None if there is no such file yet."""
    try:
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateError(f"Can't read {path}: {exc.strerror or exc}") from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise StateError(f"{path} isn't valid JSON ({exc}). Fix it, or delete it to copy every event again.") from exc
    if not isinstance(data, dict):
        raise StateError(f"{path} must hold a JSON object with {SYSTEM_KEY} and {POWER_QUALITY_KEY}.")
    values = []
    for key in (SYSTEM_KEY, POWER_QUALITY_KEY):
        value = data.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise StateError(f"{path}: {key} must be a whole number of 0 or more, not {value!r}.")
        values.append(value)
    return EventCursor(*values)


def save_cursor(path: str, cursor: EventCursor) -> None:
    """Write `cursor` to `path`, replacing the file in one step so that a power cut can't leave half a file."""
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as file:
        json.dump({SYSTEM_KEY: cursor.system, POWER_QUALITY_KEY: cursor.power_quality}, file)
        file.flush()
        os.fsync(file.fileno())  # on disk before it replaces the old file
    os.replace(temporary, path)
