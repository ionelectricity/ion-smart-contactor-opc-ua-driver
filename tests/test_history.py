"""The history file: measurements and events stored in SQLite and read back."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite
import pytest
from asyncua import Server, ua

from ion_opcua.history import History

NS = 2
VOLTAGE = ua.NodeId("SmartRelay.Channel1.Voltage", NS)


def run(coroutine):  # type: ignore[no-untyped-def]
    return asyncio.run(coroutine)


def value(volts: float, at: datetime) -> ua.DataValue:
    return ua.DataValue(ua.Variant(volts, ua.VariantType.Float), SourceTimestamp=at, ServerTimestamp=at)


async def open_history(path: Path, keep: timedelta | None = timedelta(days=30)) -> History:
    history = History(str(path), keep)
    await history.init()
    return history


def test_values_are_stored_and_read_back(tmp_path: Path) -> None:
    async def main() -> None:
        history = await open_history(tmp_path / "history.db")
        await history.new_historized_node(VOLTAGE, None)
        start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=1)
        for second, volts in enumerate((230.0, 231.5, 229.25)):  # the first has no microseconds
            await history.save_node_value(VOLTAGE, value(volts, start + timedelta(seconds=second)))
        values, _ = await history.read_node_history(VOLTAGE, start - timedelta(seconds=1), None, 0)
        assert [v.Value.Value for v in values] == [230.0, 231.5, 229.25]
        assert values[0].SourceTimestamp.replace(tzinfo=timezone.utc) == start
        await history.stop()

        again = await open_history(tmp_path / "history.db")  # a restart: the table is still there
        await again.new_historized_node(VOLTAGE, None)
        values, _ = await again.read_node_history(VOLTAGE, start - timedelta(seconds=1), None, 0)
        assert len(values) == 3
        await again.stop()

    run(main())


def test_a_node_without_history_reads_empty(tmp_path: Path) -> None:
    async def main() -> None:
        history = await open_history(tmp_path / "history.db")
        assert await history.read_node_history(VOLTAGE, None, None, 0) == ([], None)
        assert await history.read_event_history(ua.NodeId("SmartRelay", NS), None, None, 0, ua.EventFilter()) == (
            [],
            None,
        )
        await history.stop()

    run(main())


def test_old_values_are_deleted(tmp_path: Path) -> None:
    async def main() -> None:
        history = await open_history(tmp_path / "history.db", keep=timedelta(days=1))
        await history.new_historized_node(VOLTAGE, None)
        now = datetime.now(timezone.utc)
        await history.save_node_value(VOLTAGE, value(228.0, now - timedelta(days=2)))
        history._pruned.clear()  # the next insert prunes, as it would an hour later
        await history.save_node_value(VOLTAGE, value(230.0, now))
        values, _ = await history.read_node_history(VOLTAGE, now - timedelta(days=3), None, 0)
        assert [v.Value.Value for v in values] == [230.0]
        await history.stop()

    run(main())


def test_measurements_are_thinned_out(tmp_path: Path) -> None:
    async def main() -> None:
        history = History(str(tmp_path / "history.db"), timedelta(days=30), interval=0.3)
        await history.init()
        relay_on = ua.NodeId("SmartRelay.Channel1.RelayOn", NS)
        await history.new_historized_node(VOLTAGE, None)
        await history.new_historized_node(relay_on, None)
        now = datetime.now(timezone.utc)

        def at(second: float) -> datetime:
            return now + timedelta(seconds=second)

        for second, volts in enumerate((230.0, 231.0, 232.0)):  # within the interval: the first is stored ...
            await history.save_node_value(VOLTAGE, value(volts, at(second)))
        await history.flush_due()  # ... and the newest of the others waits for the interval
        await asyncio.sleep(0.35)
        await history.flush_due()  # stored now, so the value the voltage settled on is in the history
        await history.save_node_value(VOLTAGE, value(229.0, at(3)))  # waits again
        offline = ua.DataValue(StatusCode=ua.StatusCode(ua.StatusCodes.BadCommunicationError), SourceTimestamp=at(4))
        await history.save_node_value(VOLTAGE, offline)  # a new status code: stored at once, after the waiting value
        for state in (True, False, True):  # values other than numbers: every change
            await history.save_node_value(relay_on, ua.DataValue(ua.Variant(state, ua.VariantType.Boolean)))
        values, _ = await history.read_node_history(VOLTAGE, now - timedelta(seconds=1), None, 0)
        assert [v.Value.Value for v in values] == [230.0, 232.0, 229.0, None]
        assert values[-1].StatusCode.value == ua.StatusCodes.BadCommunicationError
        states, _ = await history.read_node_history(relay_on, now - timedelta(seconds=1), None, 0)
        assert [v.Value.Value for v in states] == [True, False, True]

        await history.save_node_value(VOLTAGE, value(231.0, at(5)))
        await history.save_node_value(VOLTAGE, value(233.0, at(6)))  # waits ...
        await history.stop()  # ... and is stored when the server stops
        again = await open_history(tmp_path / "history.db")
        await again.new_historized_node(VOLTAGE, None)
        values, _ = await again.read_node_history(VOLTAGE, now - timedelta(seconds=1), None, 0)
        assert [v.Value.Value for v in values][-2:] == [231.0, 233.0]
        await again.stop()

    run(main())


def test_an_event_that_cannot_be_stored_raises(tmp_path: Path) -> None:
    async def main() -> None:
        server, device, event_type, generator = await event_server([("Channel", ua.VariantType.UInt32)])
        history = await open_history(tmp_path / "history.db")
        with pytest.raises(aiosqlite.Error):  # the table wasn't made, so the driver mustn't count it as copied
            await history.save_event(generator.event)
        await history.new_event_source(device, [event_type])
        generator.event.Time = datetime(1970, 1, 1, 0, 0, 5, tzinfo=timezone.utc)  # a relay clock never set
        generator.event.ReceiveTime = datetime.now(timezone.utc)
        await history.save_event(generator.event)
        history._pruned.clear()
        await history._prune("2_SmartRelay", "_Timestamp")  # filed under when it was received: not deleted
        events, _ = await history.read_event_history(device, None, None, 0, select("Time"))
        assert [e.Time.year for e in events] == [1970]
        await history.stop()

    run(main())


def test_nothing_is_deleted_when_keeping_everything(tmp_path: Path) -> None:
    async def main() -> None:
        history = await open_history(tmp_path / "history.db", keep=None)
        await history.new_historized_node(VOLTAGE, None)
        now = datetime.now(timezone.utc)
        await history.save_node_value(VOLTAGE, value(228.0, now - timedelta(days=400)))
        await history.save_node_value(VOLTAGE, value(230.0, now))
        values, _ = await history.read_node_history(VOLTAGE, now - timedelta(days=401), None, 0)
        assert len(values) == 2
        await history.stop()

    run(main())


async def event_server(fields: list[tuple[str, ua.VariantType]]) -> tuple[Server, ua.NodeId, object, object]:
    server = Server()
    await server.init()
    ns = await server.register_namespace("urn:test")
    device = await server.nodes.objects.add_object(ua.NodeId("SmartRelay", ns), ua.QualifiedName("SmartRelay", ns))
    event_type = await server.create_custom_event_type(ns, "TestEventType", ua.ObjectIds.BaseEventType, fields)
    generator = await server.get_event_generator(event_type, device)
    return server, device.nodeid, event_type, generator


def select(*names: str) -> ua.EventFilter:
    event_filter = ua.EventFilter()
    for name in names:
        operand = ua.SimpleAttributeOperand()
        operand.TypeDefinitionId = ua.NodeId(ua.ObjectIds.BaseEventType)
        operand.AttributeId = ua.AttributeIds.Value
        operand.BrowsePath = [ua.QualifiedName(name, 0)]
        event_filter.SelectClauses.append(operand)
    return event_filter


def test_events_are_stored_and_read_back(tmp_path: Path) -> None:
    async def main() -> None:
        server, device, event_type, generator = await event_server(
            [("Channel", ua.VariantType.UInt32), ("Value", ua.VariantType.Float)]
        )
        history = await open_history(tmp_path / "history.db")
        await history.new_event_source(device, [event_type])
        when = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)  # no microseconds
        generator.event.Channel = 2
        generator.event.Value = 196.5
        generator.event.Message = ua.LocalizedText("Voltage dip on channel 2")
        generator.event.Time = when
        await history.save_event(generator.event)
        fields = select("Time", "Message", "Channel", "Value")
        hour = timedelta(hours=1)
        events, _ = await history.read_event_history(device, when - hour, when + hour, 0, fields)
        assert len(events) == 1
        stored = events[0]
        assert stored.Channel == 2
        assert stored.Value == pytest.approx(196.5)
        assert stored.Message.Text == "Voltage dip on channel 2"
        assert stored.Time.replace(tzinfo=timezone.utc) == when
        await history.stop()

        # A later version of the server adds a field: the table gains a column, and old rows keep theirs.
        server2, device2, event_type2, generator2 = await event_server(
            [("Channel", ua.VariantType.UInt32), ("Value", ua.VariantType.Float), ("Kind", ua.VariantType.String)]
        )
        again = await open_history(tmp_path / "history.db")
        await again.new_event_source(device2, [event_type2])
        generator2.event.Channel = 3
        generator2.event.Value = 262.0
        generator2.event.Kind = "swell"
        generator2.event.Time = when + timedelta(minutes=1)
        await again.save_event(generator2.event)
        fields = select("Channel", "Kind")
        events, _ = await again.read_event_history(device2, when - timedelta(hours=1), None, 0, fields)
        assert [(e.Channel, e.Kind) for e in events] == [(2, None), (3, "swell")]
        await again.stop()

    run(main())
    with sqlite3.connect(tmp_path / "history.db") as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
