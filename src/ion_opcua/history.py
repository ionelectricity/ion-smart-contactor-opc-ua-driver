"""The server's history: measurements and events in one SQLite file, read by OPC UA clients with HistoryRead.

This is asyncua's SQLite history (HistorySQLite) with these changes:

- Table names without quotes. asyncua names a table after its node ID, quotes included for string node IDs, and
  then refuses the name.
- Events are written directly, with a column for every field of the event types the source node emits. Columns
  that a newer version of the server adds are added to an existing table. A failed insert raises, so that the
  driver doesn't count the event as copied.
- Timestamps are always written with microseconds, in UTC, so that every row reads back.
- Old rows are deleted once an hour, with an index on the time column, instead of a full scan after every insert.
- Measurements can be thinned out to one row per node and interval, so that a month of history stays small.
- The file uses SQLite's write-ahead log, so that frequent small writes stay cheap on an SD card. Events are
  committed with a full sync, before the driver saves its cursor.
- Reading the history of a node that has none gives an empty answer instead of an error.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiosqlite
from asyncua import Node, ua
from asyncua.common.events import Event
from asyncua.server.history_sql import HistorySQLite
from asyncua.ua.ua_binary import variant_to_binary

_LOGGER = logging.getLogger(__name__)

PRUNE_EVERY = 3600.0  # seconds between deletions of old rows, per table
EARLIEST = datetime(2020, 1, 1, tzinfo=timezone.utc)  # an event stamped before this comes from a clock never set
LATEST = timedelta(minutes=5)  # ... and so does one stamped further ahead than this


def sql_time(value: datetime) -> str:
    """A time as the history file stores it: ISO 8601 in UTC, always with microseconds."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(" ", timespec="microseconds")


def _read_time(value: bytes) -> datetime:
    """A TIMESTAMP column as a datetime in UTC. asyncua's history reads them through sqlite3's converters; this
    one takes the place of sqlite3's default, which Python deprecated in 3.12."""
    parsed = datetime.fromisoformat(value.decode())
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


sqlite3.register_converter("TIMESTAMP", _read_time)


_NUMBERS = frozenset({ua.VariantType.Float, ua.VariantType.Double})


class History(HistorySQLite):
    """The history file. `keep` is how long rows are kept; None keeps them all.

    `interval` thins out measurements: a number is stored at most once per `interval` seconds per node, unless
    its status code changes. A change that comes sooner waits, and flush_due() stores the newest of those once
    the interval has passed, so that the value a measurement settles on is always stored. Other values (on or
    off, modes) are stored at every change. 0 stores every change.
    """

    def __init__(self, path: str, keep: timedelta | None, interval: float = 0.0) -> None:
        super().__init__(path)
        self.keep = keep
        self.interval = interval
        self._pruned: dict[str, float] = {}  # table: time.monotonic() of its last pruning
        self._stored: dict[ua.NodeId, tuple[float, int]] = {}  # node: time.monotonic() and status of its last row
        self._waiting: dict[ua.NodeId, ua.DataValue] = {}  # node: its newest value not stored yet
        self._open = False

    async def init(self) -> None:
        await super().init()
        self._open = True
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA synchronous=NORMAL")

    async def stop(self) -> None:
        if self._open:
            await self.flush_due(everything=True)
            self._open = False
        await super().stop()

    def _get_table_name(self, node_id: ua.NodeId) -> str:
        return f"{node_id.NamespaceIndex}_{node_id.Identifier}"

    # Measurements

    async def new_historized_node(self, node_id: ua.NodeId, period: timedelta | None, count: int = 0) -> None:
        table = self._get_table_name(node_id)
        try:
            await self._db.execute(
                f'CREATE TABLE IF NOT EXISTS "{table}" (_Id INTEGER PRIMARY KEY NOT NULL, ServerTimestamp TIMESTAMP, '
                "SourceTimestamp TIMESTAMP, StatusCode INTEGER, Value TEXT, VariantType TEXT, VariantBinary BLOB)"
            )
            await self._db.execute(f'CREATE INDEX IF NOT EXISTS "{table}.time" ON "{table}" (SourceTimestamp)')
            await self._db.commit()
        except aiosqlite.Error as exc:  # the server goes on without this node's history
            _LOGGER.error("Couldn't prepare the history of %s: %s", node_id.to_string(), exc)
            return
        self._datachanges_period[node_id] = self.keep, 0

    async def save_node_value(self, node_id: ua.NodeId, datavalue: ua.DataValue) -> None:
        if node_id not in self._datachanges_period:
            return  # its table couldn't be made
        variant = datavalue.Value if datavalue.Value is not None else ua.Variant(None)
        status = datavalue.StatusCode.value if datavalue.StatusCode is not None else 0
        if self.interval > 0 and variant.VariantType in _NUMBERS:
            last = self._stored.get(node_id)
            if last is not None and last[1] == status and time.monotonic() - last[0] < self.interval:
                self._waiting[node_id] = datavalue
                return
        waiting = self._waiting.pop(node_id, None)
        if waiting is not None:  # the last value before a new status code, such as the relay going away
            await self._insert(node_id, waiting)
        await self._insert(node_id, datavalue)

    async def flush_due(self, *, everything: bool = False) -> None:
        """Store each value that waits for its interval, once the interval has passed (or at once)."""
        now = time.monotonic()
        for node_id, datavalue in list(self._waiting.items()):
            last = self._stored.get(node_id)
            if everything or last is None or now - last[0] >= self.interval:
                del self._waiting[node_id]
                await self._insert(node_id, datavalue)

    async def _insert(self, node_id: ua.NodeId, datavalue: ua.DataValue) -> None:
        table = self._get_table_name(node_id)
        now = datetime.now(timezone.utc)
        variant = datavalue.Value if datavalue.Value is not None else ua.Variant(None)
        status = datavalue.StatusCode.value if datavalue.StatusCode is not None else 0
        self._stored[node_id] = time.monotonic(), status
        row = (
            sql_time(datavalue.ServerTimestamp or now),
            sql_time(datavalue.SourceTimestamp or datavalue.ServerTimestamp or now),
            status,
            str(variant.Value),
            variant.VariantType.name,
            sqlite3.Binary(variant_to_binary(variant)),
        )
        try:
            await self._db.execute(f'INSERT INTO "{table}" VALUES (NULL, ?, ?, ?, ?, ?, ?)', row)
            await self._db.commit()
        except aiosqlite.Error as exc:
            _LOGGER.error("Couldn't store a value of %s in the history: %s", node_id.to_string(), exc)
            return
        await self._prune(table, "SourceTimestamp")

    async def read_node_history(
        self, node_id: ua.NodeId, start: datetime | None, end: datetime | None, nb_values: int
    ) -> tuple[list[ua.DataValue], datetime | None]:
        if node_id not in self._datachanges_period:
            return [], None
        return await super().read_node_history(node_id, start, end, nb_values)

    # Events

    async def new_event_source(self, source_id: ua.NodeId, event_types: list[Node]) -> None:
        """Get the table of `source_id`'s events ready, with a column for every field of `event_types`."""
        fields = sorted(set(await self._get_event_fields(event_types)))  # types can share a field name
        self._event_fields[source_id] = fields
        self._datachanges_period[source_id] = self.keep
        table = self._get_table_name(source_id)
        columns = "".join(f', "{name}" BLOB' for name in fields)
        await self._db.execute(
            f'CREATE TABLE IF NOT EXISTS "{table}" '
            f"(_Id INTEGER PRIMARY KEY NOT NULL, _Timestamp TIMESTAMP, _EventTypeName TEXT{columns})"
        )
        async with self._db.execute(f'PRAGMA table_info("{table}")') as cursor:
            existing = {row[1] async for row in cursor}
        for name in fields:
            if name not in existing:  # a field that an earlier version of the server didn't have
                await self._db.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" BLOB')
        await self._db.execute(f'CREATE INDEX IF NOT EXISTS "{table}.time" ON "{table}" (_Timestamp)')
        await self._db.commit()

    async def save_event(self, event: Event) -> None:
        """Store `event` in the table of the node that emitted it (see new_event_source). Raises aiosqlite.Error
        when it can't, and returns once the row is on disk."""
        source_id = event.emitting_node
        fields = self._event_fields.get(source_id)
        if fields is None:
            raise aiosqlite.Error(f"events of {source_id.to_string()} have no table: new_event_source() wasn't called")
        table = self._get_table_name(source_id)
        names, values = [], []
        for name in fields:
            value = getattr(event, name, None)
            if value is None:
                continue  # stored as NULL, which reads back as an empty Variant
            names.append(f'"{name}"')
            values.append(sqlite3.Binary(variant_to_binary(ua.Variant(value, event.data_types[name]))))
        event_type = getattr(event, "EventType", None)
        columns = "".join(f", {name}" for name in names)
        placeholders = ", ?" * len(names)
        await self._db.execute("PRAGMA synchronous=FULL")  # on disk before the driver saves its cursor
        try:
            await self._db.execute(
                f'INSERT INTO "{table}" (_Id, _Timestamp, _EventTypeName{columns}) VALUES (NULL, ?, ?{placeholders})',
                (sql_time(_stamp(event)), event_type.to_string() if event_type is not None else None, *values),
            )
            await self._db.commit()
        finally:
            await self._db.execute("PRAGMA synchronous=NORMAL")
        await self._prune(table, "_Timestamp")

    async def read_event_history(
        self, source_id: ua.NodeId, start: datetime | None, end: datetime | None, nb_values: int, evfilter: Any
    ) -> tuple[list[Event], Any]:
        if source_id not in self._event_fields:
            return [], None
        return await super().read_event_history(source_id, start, end, nb_values, evfilter)

    async def _prune(self, table: str, column: str) -> None:
        if self.keep is None:
            return
        now = time.monotonic()
        last = self._pruned.get(table)
        if last is not None and now - last < PRUNE_EVERY:
            return
        self._pruned[table] = now
        oldest = sql_time(datetime.now(timezone.utc) - self.keep)
        try:
            await self._db.execute(f'DELETE FROM "{table}" WHERE "{column}" < ?', (oldest,))
            await self._db.commit()
        except aiosqlite.Error as exc:
            _LOGGER.error("Couldn't delete old rows of %s from the history: %s", table, exc)


def _stamp(event: Event) -> datetime:
    """The time an event is filed under: when it happened, unless the relay's clock wasn't set then. Such an
    event is filed under when the server received it, so that it isn't deleted as old at once."""
    now = datetime.now(timezone.utc)
    happened = getattr(event, "Time", None) or now
    if happened.tzinfo is None:
        happened = happened.replace(tzinfo=timezone.utc)
    if EARLIEST <= happened <= now + LATEST:
        return happened
    return getattr(event, "ReceiveTime", None) or now
