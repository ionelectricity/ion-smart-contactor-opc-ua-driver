"""The OPC UA side: the relay's address space, its methods, and its events with history.

    Objects/
      SmartRelay                 the relay: identity, connection, totals, methods for every group
        Channel1 ... Channel4    the measurements of each channel
        Group1 ... Group4        the relay groups that exist, with their state and methods

Values come from ion-lan's readings, and the methods call ion-lan's commands. Nothing here talks to the relay
directly.
"""

from __future__ import annotations

import asyncio
import logging
import re
import socket
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from asyncua import Node, Server, ua
from ion_lan import (
    AsyncSmartRelay,
    AuthenticationError,
    CommandTimeoutError,
    DeviceBusyError,
    DeviceConnectionError,
    DeviceEvent,
    DeviceEventKind,
    GroupError,
    IonLanError,
    NoDataError,
    NotSupportedError,
    PowerQualityEvent,
    PowerQualityKind,
    RelayChanged,
    RelayEvent,
    RelayGroup,
    RelayInfo,
    RelayLockedError,
    RelayMode,
    RelayModeError,
    RelayReading,
    TLSError,
)

from . import __version__
from ._concurrent import ConcurrentCallServer
from .config import ServerConfig
from .history import History

_LOGGER = logging.getLogger(__name__)

NAMESPACE_URI = "http://ionelectricity.com/UA/SmartRelay/"
PRODUCT_URI = "urn:ionelectricity.com:ion-opcua"
MANUFACTURER = "iON Intelligent Electricity"
ROOT = "SmartRelay"
CHANNELS = (1, 2, 3, 4)

GOOD = ua.StatusCodes.Good
WAITING = ua.StatusCodes.BadWaitingForInitialData  # before the first reading
OFFLINE = ua.StatusCodes.BadCommunicationError  # the relay can't be read just now
STALE = ua.StatusCodes.UncertainLastUsableValue  # the relay's measurements are more than 30 s old
CLOCK_AHEAD = timedelta(minutes=5)  # a reading further in the future than this means the relay's clock is wrong
CLOCK_BEHIND = timedelta(days=1)  # ... and so does one older than this (a stale reading is a few minutes old)


# Engineering units, as UNECE codes (OPC UA Part 8, EUInformation).

def _unit(code: str, symbol: str, description: str) -> ua.EUInformation:
    unit_id = 0
    for char in code:
        unit_id = (unit_id << 8) | ord(char)
    return ua.EUInformation(
        NamespaceUri="http://www.opcfoundation.org/UA/units/un/cefact",
        UnitId=unit_id,
        DisplayName=ua.LocalizedText(symbol),
        Description=ua.LocalizedText(description),
    )


VOLT = _unit("VLT", "V", "volt")
AMPERE = _unit("AMP", "A", "ampere")
WATT = _unit("WTT", "W", "watt")
VOLT_AMPERE = _unit("D46", "VA", "volt ampere")
HERTZ = _unit("HTZ", "Hz", "hertz")
WATT_HOUR = _unit("WHR", "Wh", "watt hour")
PERCENT = _unit("P1", "%", "percent")
ONE = _unit("C62", "1", "one")


@dataclass(frozen=True)
class Measurement:
    """A number the relay measures: its browse name, where it comes from, its unit and its range."""

    name: str
    attribute: str  # of ion-lan's ChannelReading or RelayReading
    unit: ua.EUInformation
    description: str
    low: float | None = None  # EURange; None for counters, which have no range
    high: float | None = None
    scale: float = 1.0  # ratios are shown in percent


CHANNEL_MEASUREMENTS = (
    Measurement("Voltage", "voltage", VOLT, "RMS voltage.", 0.0, 650.0),
    Measurement("Current", "current", AMPERE, "RMS current.", 0.0, 65.0),
    Measurement("ActivePower", "active_power", WATT, "Active power; negative while the circuit exports.",
                -32000.0, 32000.0),
    Measurement("ApparentPower", "apparent_power", VOLT_AMPERE, "Apparent power.", 0.0, 32000.0),
    Measurement("PowerFactor", "power_factor", ONE, "Power factor, -1 to 1; negative while exporting.", -1.0, 1.0),
    Measurement("Frequency", "frequency", HERTZ, "Frequency.", 0.0, 65.0),
    Measurement("EnergyImported", "energy_imported", WATT_HOUR, "The channel's import counter."),
    Measurement("EnergyExported", "energy_exported", WATT_HOUR, "The channel's export counter."),
    Measurement("VoltageTHD", "voltage_thd", PERCENT, "Total harmonic distortion of the voltage.", 0.0, 100.0,
                100.0),
    Measurement("CurrentTHD", "current_thd", PERCENT, "Total harmonic distortion of the current.", 0.0, 100.0,
                100.0),
)

RELAY_MEASUREMENTS = (
    Measurement("ActivePower", "active_power", WATT, "Active power of the four channels together.",
                -128000.0, 128000.0),
    Measurement("EnergyImported", "energy_imported", WATT_HOUR, "The four channels' import counters, added up."),
    Measurement("EnergyExported", "energy_exported", WATT_HOUR, "The four channels' export counters, added up."),
)


# Modes

def parse_mode(text: str) -> RelayMode | None:
    """The commandable mode a method argument names, or None.

    Takes the relay's names (schedule, manual_override, managed) in any case, with spaces or hyphens for the
    underscore, or written together (ManualOverride).
    """
    key = re.sub(r"[\s_-]+", "", text).lower()
    for mode in RelayMode.COMMANDABLE:
        if mode.value.replace("_", "") == key:
            return mode
    return None


def selected_mode(group: RelayGroup) -> str:
    """The group's mode as one of the three that SetGroupMode chooses, or "" when it is in none of them.

    A schedule override is a switch command on top of the schedule, so its group is on its schedule.
    """
    if group.mode in RelayMode.COMMANDABLE:
        return group.mode.value
    if group.mode is RelayMode.SCHEDULE_OVERRIDE:
        return RelayMode.SCHEDULE.value
    return ""


def group_title(group: int, channels: Sequence[int]) -> str:
    """ "Group 1: channels 1, 2, 3" """
    listed = ", ".join(str(c) for c in channels)
    return f"Group {group}: channel{'s' if len(channels) > 1 else ''} {listed}"


def status_for(error: BaseException) -> int:
    """The status code a method answers when ion-lan raises `error`."""
    if isinstance(error, RelayModeError):  # the group's mode refuses it, or it is locked
        return ua.StatusCodes.BadInvalidState
    if isinstance(error, GroupError):  # the group stopped existing: an installer regrouped the channels
        return ua.StatusCodes.BadNotFound
    if isinstance(error, CommandTimeoutError):
        return ua.StatusCodes.BadTimeout
    if isinstance(error, DeviceBusyError):  # also DeviceNotReadyError: the relay is starting
        return ua.StatusCodes.BadResourceUnavailable
    if isinstance(error, (DeviceConnectionError, TLSError, AuthenticationError)):
        return ua.StatusCodes.BadCommunicationError
    if isinstance(error, NoDataError):
        return ua.StatusCodes.BadNoData
    if isinstance(error, NotSupportedError):
        return ua.StatusCodes.BadNotSupported
    if isinstance(error, ValueError):
        return ua.StatusCodes.BadInvalidArgument
    if isinstance(error, IonLanError):
        return ua.StatusCodes.BadDeviceFailure
    return ua.StatusCodes.BadInternalError


# Event messages

def _seconds(duration: float) -> str:
    return f"{duration:.3f}".rstrip("0").rstrip(".") + " s"


def _join(items: Sequence[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


_PQ_NAMES = {
    PowerQualityKind.INTERRUPTION: "Interruption",
    PowerQualityKind.DIP: "Voltage dip",
    PowerQualityKind.SWELL: "Voltage swell",
    PowerQualityKind.RAPID_VOLTAGE_CHANGE: "Rapid voltage change",
}


def power_quality_message(event: PowerQualityEvent) -> str:
    """ "Voltage dip on channel 2: 196 V for 0.12 s" """
    name = _PQ_NAMES.get(event.kind) or f"Voltage event {event.raw_type}"
    if event.kind is PowerQualityKind.INTERRUPTION:
        return f"{name} on channel {event.channel} for {_seconds(event.duration)}"
    return f"{name} on channel {event.channel}: {event.voltage:g} V for {_seconds(event.duration)}"


def relay_changed_message(event: RelayChanged) -> str:
    """ "Channel 1 switched on; channels 2 and 3 switched off" """
    parts = []
    for on in (True, False):
        channels = [str(c.channel) for c in event.changes if c.on is on]
        if channels:
            plural = "s" if len(channels) > 1 else ""
            parts.append(f"channel{plural} {_join(channels)} switched {'on' if on else 'off'}")
    if not parts:
        return "The relay logged its relays' states; none switched"
    text = "; ".join(parts)
    return text[0].upper() + text[1:]


_DEVICE_MESSAGES = {
    DeviceEventKind.POWER_UP: "The relay powered up",
    DeviceEventKind.CLOCK_CHANGED: "The relay's clock was set",
    DeviceEventKind.CLOCK_SYNCHRONIZED: "The relay's clock was synchronised",
}


def device_message(event: DeviceEvent) -> str:
    return _DEVICE_MESSAGES.get(event.kind) or f"Device event {event.raw_type}"


_PQ_SEVERITY = {PowerQualityKind.INTERRUPTION: 800, PowerQualityKind.DIP: 700, PowerQualityKind.SWELL: 700}
_NULL_TIME = ua.get_win_epoch()  # OPC UA's null DateTime


def _local_time(when: datetime) -> ua.TimeZoneDataType:
    """The LocalTime field of an event: this computer's offset from UTC at `when`, as asyncua fills it in."""
    local = time.localtime(when.timestamp())
    return ua.TimeZoneDataType(Offset=local.tm_gmtoff // 60, DaylightSavingInOffset=bool(local.tm_isdst > 0))


# Address space

@dataclass
class _GroupNodes:
    node: Node
    channels: tuple[int, ...]
    historized: list[Node] = field(default_factory=list)


@dataclass(frozen=True)
class _Input:
    name: str
    variant_type: ua.VariantType
    description: str


ON_INPUT = _Input("On", ua.VariantType.Boolean, "True switches the relays on (closed), False off (open).")
MODE_INPUT = _Input(
    "Mode", ua.VariantType.String, "schedule, manual_override or managed (see ReportedMode for the others)."
)

Action = Callable[..., Awaitable[RelayReading]]


class RelayServer:
    """An OPC UA server for one relay.

    The driver calls show_info(), show_reading(), show_offline() and publish_event() with what ion-lan returns;
    the methods call `relay` (None leaves the methods out). Start with start(), end with stop().
    """

    def __init__(self, config: ServerConfig, relay: AsyncSmartRelay | None, *, command_timeout: float = 10.0) -> None:
        self.config = config
        self._relay = relay
        self._command_timeout = command_timeout
        keep = timedelta(days=config.history_days) if config.history_days > 0 else None
        self.history = History(config.history_file, keep, config.history_interval)
        self.server: Server = ConcurrentCallServer()
        self.server.iserver.history_manager.set_storage(self.history)
        self.idx = 0
        self._nodes: dict[str, ua.NodeId] = {}  # "Channel1.Voltage": its node ID
        self._values: dict[str, tuple[Any, ua.VariantType]] = {}  # the last value written to each
        self._groups: dict[int, _GroupNodes] = {}
        self._relay_node: Node | None = None
        self._generators: dict[str, Any] = {}
        self._event_types: list[Node] = []
        self._applied = float("-inf")  # time.monotonic() when the reading on show was started
        self._lock = asyncio.Lock()  # one change of the address space at a time
        self._started = False
        self._clock_wrong = False

    # Start and stop

    @property
    def endpoint(self) -> str:
        return self.config.endpoint

    async def start(self) -> None:
        """Open the history file and listen on the endpoint. Raises OSError when either fails."""
        server = self.server
        try:
            try:
                await server.init()  # opens the history file
            except sqlite3.Error as exc:
                raise OSError(f"Can't open the history file {self.config.history_file}: {exc}") from exc
            server.set_endpoint(self.config.endpoint)
            server.set_server_name(self.config.name)
            server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
            server.set_identity_tokens([ua.AnonymousIdentityToken])
            await server.set_application_uri(f"{PRODUCT_URI}:{socket.gethostname()}")
            built = datetime.fromtimestamp(Path(__file__).stat().st_mtime, timezone.utc)
            await server.set_build_info(PRODUCT_URI, MANUFACTURER, "ion-opcua", __version__, __version__, built)
            self.idx = await server.register_namespace(NAMESPACE_URI)
            historized = await self._build()
            await server.start()
            self._started = True
            await server.historize_node_data_change(historized, period=timedelta(days=1))
            assert self._relay_node is not None
            await self.history.new_event_source(self._relay_node.nodeid, self._event_types)
            await self._relay_node.set_event_notifier(
                [ua.EventNotifier.SubscribeToEvents, ua.EventNotifier.HistoryRead]
            )
        except BaseException:
            await self._abort()
            raise

    async def stop(self) -> None:
        if self._started:
            self._started = False
            await self.server.stop()  # also closes the history file

    async def _abort(self) -> None:
        """Undo a start that failed half-way, so that no thread or socket is left behind."""
        try:
            if self._started:
                await self.stop()
            else:
                await self.history.stop()
        except Exception:  # the history file may not have opened at all
            _LOGGER.debug("Cleaning up after a failed start", exc_info=True)

    # What the driver shows

    async def show_info(self, info: RelayInfo) -> None:
        async with self._lock:
            await self._write("SerialNumber", info.serial_number, ua.VariantType.String)
            await self._write("FirmwareVersion", info.firmware_version, ua.VariantType.String)
            await self._write("ControllerVersion", info.controller_version, ua.VariantType.String)

    async def show_reading(self, reading: RelayReading, started: float) -> None:
        """Show `reading`, which the driver began to read at time.monotonic() `started`. A reading that began
        before the one on show (a poll that overlapped a command) is dropped."""
        async with self._lock:
            if started < self._applied:
                return
            self._applied = started
            now = datetime.now(timezone.utc)
            measured = STALE if reading.stale else GOOD
            measured_at = self._source_time(reading.time, now)
            await self._write("Stale", reading.stale, ua.VariantType.Boolean, when=now)
            for m in RELAY_MEASUREMENTS:
                await self._write(m.name, getattr(reading, m.attribute) * m.scale, ua.VariantType.Double,
                                  measured, measured_at)
            for channel in reading.channels:
                prefix = f"Channel{channel.channel}."
                for m in CHANNEL_MEASUREMENTS:
                    await self._write(prefix + m.name, getattr(channel, m.attribute) * m.scale,
                                      ua.VariantType.Double, measured, measured_at)
                await self._write(prefix + "RelayOn", channel.relay_on, ua.VariantType.Boolean, when=now)
                await self._write(prefix + "Group", channel.group, ua.VariantType.UInt32, when=now)
            await self._show_groups(reading.groups, now)
            # Last, so that a client that sees Connected become true finds every other value updated too.
            await self._write("Connected", True, ua.VariantType.Boolean, when=now)
            await self.history.flush_due()

    def _source_time(self, measured: datetime, now: datetime) -> datetime:
        """When the relay measured, for the SourceTimestamp: its own time, unless its clock is clearly wrong (a
        relay whose clock was never set), which would put the values outside the history's time range."""
        wrong = measured > now + CLOCK_AHEAD or measured < now - CLOCK_BEHIND
        if wrong != self._clock_wrong:
            self._clock_wrong = wrong
            if wrong:
                _LOGGER.warning(
                    "The relay's clock says %s UTC. Until it is set, measurements carry this computer's time.",
                    measured.strftime("%Y-%m-%d %H:%M:%S"),
                )
            else:
                _LOGGER.info("The relay's clock is right again.")
        return now if wrong else measured

    async def show_offline(self) -> None:
        """The relay can't be read: every value it gave gets BadCommunicationError (and, as OPC UA has it, a
        null value) until the next reading."""
        async with self._lock:
            now = datetime.now(timezone.utc)
            await self._write("Connected", False, ua.VariantType.Boolean, when=now)
            for name, (value, variant_type) in list(self._values.items()):
                if name in ("Connected", "SerialNumber", "FirmwareVersion", "ControllerVersion"):
                    continue
                await self._write(name, value, variant_type, OFFLINE, now)
            self._applied = time.monotonic()  # a poll that was under way doesn't undo this
            await self.history.flush_due()

    async def publish_event(self, event: RelayEvent) -> None:
        """Send one of the relay's events to subscribers, and store it in the history."""
        relay = self._relay_node
        assert relay is not None
        source, source_name = relay.nodeid, ROOT
        if isinstance(event, PowerQualityEvent):
            generator = self._generators["PowerQuality"]
            if event.channel in CHANNELS:
                source, source_name = self._node(f"Channel{event.channel}"), f"Channel{event.channel}"
            fields = {
                "Kind": event.kind.value,
                "Channel": event.channel,
                "StartTime": event.start,
                "DurationMs": round(event.duration * 1000),
                "Voltage": event.voltage,
                "SteadyStateChange": event.steady_state_change,
            }
            message, severity = power_quality_message(event), _PQ_SEVERITY.get(event.kind, 500)
        elif isinstance(event, RelayChanged):
            generator = self._generators["RelayChanged"]
            fields = {"Before": list(event.before), "After": list(event.after)}
            message, severity = relay_changed_message(event), 300
        else:
            generator = self._generators["Device"]
            fields = {
                "Kind": event.kind.value,
                "ClockBefore": event.clock_before or _NULL_TIME,
                "ClockAfter": event.clock_after or _NULL_TIME,
            }
            message, severity = device_message(event), 500 if event.kind is DeviceEventKind.POWER_UP else 300
        opcua_event = generator.event
        received = datetime.now(timezone.utc)
        opcua_event.EventId = uuid.uuid4().hex.encode("ascii")
        opcua_event.Time = event.time
        opcua_event.ReceiveTime = received
        opcua_event.LocalTime = _local_time(event.time)
        opcua_event.Message = ua.LocalizedText(message)
        opcua_event.SourceNode = source
        opcua_event.SourceName = source_name
        opcua_event.Severity = severity
        opcua_event.RecordIndex = event.index
        for name, value in fields.items():
            setattr(opcua_event, name, value)
        # First the history: if that fails, the driver tries this event again later, and nobody got it twice.
        await self.history.save_event(opcua_event)
        relay_id = opcua_event.emitting_node
        subscriptions = self.server.iserver.isession.subscription_service
        try:
            await subscriptions.trigger_event(opcua_event)
            # Clients that subscribe to the Server object, as many do by default, get the relay's events too.
            opcua_event.emitting_node = ua.NodeId(ua.ObjectIds.Server)
            await subscriptions.trigger_event(opcua_event)
        except Exception:  # stored already: the event counts as copied
            _LOGGER.exception("Couldn't send an event to the subscribers.")
        finally:
            opcua_event.emitting_node = relay_id

    # Building the address space

    def _node(self, path: str) -> ua.NodeId:
        return ua.NodeId(f"{ROOT}.{path}" if path else ROOT, self.idx)

    async def _build(self) -> list[Node]:
        """The relay, its channels and the event types. The groups follow with the first reading."""
        objects = self.server.nodes.objects
        relay = await self._add_object(objects, "", ROOT, self.config.name, "An iON Smart Relay.")
        self._relay_node = relay
        historized = []
        for name, description in (
            ("SerialNumber", "The relay's serial number."),
            ("FirmwareVersion", "The firmware of the relay's network chip, which serves its local API."),
            ("ControllerVersion", "The firmware of the relay's measuring chip."),
        ):
            await self._add_variable(relay, name, "", ua.VariantType.String, description)
        historized.append(await self._add_variable(
            relay, "Connected", False, ua.VariantType.Boolean, "Whether the server reads the relay just now.",
            status=GOOD,
        ))
        historized.append(await self._add_variable(
            relay, "Stale", False, ua.VariantType.Boolean,
            "True when the relay's measurements are more than 30 seconds old, which points to a fault in the relay.",
        ))
        for m in RELAY_MEASUREMENTS:
            historized.append(await self._add_analog(relay, m.name, m))
        for channel in CHANNELS:
            path = f"Channel{channel}"
            node = await self._add_object(
                relay, path, path, f"Channel {channel}", f"The measurements of channel {channel}."
            )
            await relay.add_reference(node.nodeid, ua.ObjectIds.HasEventSource)
            for m in CHANNEL_MEASUREMENTS:
                historized.append(await self._add_analog(node, f"{path}.{m.name}", m))
            historized.append(await self._add_variable(
                node, f"{path}.RelayOn", False, ua.VariantType.Boolean, "Whether the channel's relay is on (closed)."
            ))
            await self._add_variable(
                node, f"{path}.Group", 0, ua.VariantType.UInt32, "The relay group the channel is in."
            )
        if self._relay is not None:
            await self._add_method(
                relay, "SwitchAllGroups", "Switch every relay group on or off. Each group must be in manual override.",
                [ON_INPUT], lambda on: self._switch(None, on),
            )
            await self._add_method(
                relay, "SetAllGroupsMode",
                "Give every relay group the same mode: schedule, manual_override or managed.",
                [MODE_INPUT], lambda mode: self._set_mode(None, mode),
            )
        await self._add_event_types(relay)
        server_object = self.server.get_node(ua.ObjectIds.Server)
        await server_object.add_reference(relay.nodeid, ua.ObjectIds.HasNotifier)
        return historized

    async def _add_event_types(self, relay: Node) -> None:
        base = await self._add_event_type(
            "SmartRelayEventType", ua.ObjectIds.BaseEventType, [("RecordIndex", ua.VariantType.UInt32)]
        )
        power_quality = await self._add_event_type("PowerQualityEventType", base.nodeid, [
            ("Kind", ua.VariantType.String),
            ("Channel", ua.VariantType.UInt32),
            ("StartTime", ua.VariantType.DateTime),
            ("DurationMs", ua.VariantType.UInt32),
            ("Voltage", ua.VariantType.Double),
            ("SteadyStateChange", ua.VariantType.Double),
        ])
        # Before and After hold each channel's relay, channel 1 first.
        relay_changed = await self._add_event_type(
            "RelayChangedEventType", base.nodeid,
            [("Before", ua.VariantType.Boolean), ("After", ua.VariantType.Boolean)], arrays=True,
        )
        device = await self._add_event_type("DeviceEventType", base.nodeid, [
            ("Kind", ua.VariantType.String),
            ("ClockBefore", ua.VariantType.DateTime),
            ("ClockAfter", ua.VariantType.DateTime),
        ])
        self._event_types = [power_quality, relay_changed, device]
        for key, event_type in (("PowerQuality", power_quality), ("RelayChanged", relay_changed), ("Device", device)):
            self._generators[key] = await self.server.get_event_generator(event_type, relay)

    async def _add_event_type(
        self, name: str, base: ua.NodeId | int, fields: Sequence[tuple[str, ua.VariantType]], *, arrays: bool = False
    ) -> Node:
        idx = self.idx
        parent = self.server.get_node(base)
        event_type = await parent.add_object_type(ua.NodeId(name, idx), ua.QualifiedName(name, idx))
        for field_name, variant_type in fields:
            default = ua.get_default_value(variant_type)
            value = [default] * len(CHANNELS) if arrays else default
            prop = await event_type.add_property(
                ua.NodeId(f"{name}.{field_name}", idx), ua.QualifiedName(field_name, idx),
                ua.Variant(value, variant_type), datatype=ua.NodeId(variant_type.value),
            )
            await prop.set_modelling_rule(True)
            if arrays:
                await self.server.write_attribute_value(
                    prop.nodeid, ua.DataValue(ua.Variant(ua.ValueRank.OneDimension, ua.VariantType.Int32)),
                    ua.AttributeIds.ValueRank,
                )
        return event_type

    async def _add_object(self, parent: Node, path: str, name: str, display: str, description: str) -> Node:
        item = ua.AddNodesItem()
        item.RequestedNewNodeId = self._node(path)
        item.BrowseName = ua.QualifiedName(name, self.idx)
        item.NodeClass = ua.NodeClass.Object
        item.ParentNodeId = parent.nodeid
        item.ReferenceTypeId = ua.NodeId(ua.ObjectIds.Organizes if parent.nodeid == ua.NodeId(
            ua.ObjectIds.ObjectsFolder) else ua.ObjectIds.HasComponent)
        item.TypeDefinition = ua.NodeId(ua.ObjectIds.BaseObjectType)
        attrs = ua.ObjectAttributes()
        attrs.DisplayName = ua.LocalizedText(display)
        attrs.Description = ua.LocalizedText(description)
        attrs.EventNotifier = 0
        item.NodeAttributes = attrs
        return await self._add_node(item)

    async def _add_variable(
        self,
        parent: Node,
        path: str,
        value: Any,
        variant_type: ua.VariantType,
        description: str,
        *,
        type_definition: int = ua.ObjectIds.BaseDataVariableType,
        status: int = WAITING,
    ) -> Node:
        node_id = self._node(path)
        array = isinstance(value, list)
        item = ua.AddNodesItem()
        item.RequestedNewNodeId = node_id
        item.BrowseName = ua.QualifiedName(path.rsplit(".", 1)[-1], self.idx)
        item.NodeClass = ua.NodeClass.Variable
        item.ParentNodeId = parent.nodeid
        item.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasComponent)
        item.TypeDefinition = ua.NodeId(type_definition)
        attrs = ua.VariableAttributes()
        attrs.DisplayName = ua.LocalizedText(item.BrowseName.Name)
        attrs.Description = ua.LocalizedText(description)
        attrs.DataType = ua.NodeId(variant_type.value)
        attrs.Value = ua.Variant(value, variant_type)
        attrs.ValueRank = ua.ValueRank.OneDimension if array else ua.ValueRank.Scalar
        attrs.ArrayDimensions = [0] if array else None
        attrs.AccessLevel = ua.AccessLevel.CurrentRead.mask
        attrs.UserAccessLevel = ua.AccessLevel.CurrentRead.mask
        attrs.WriteMask = 0
        attrs.UserWriteMask = 0
        attrs.Historizing = False
        item.NodeAttributes = attrs
        node = await self._add_node(item)
        if status != GOOD:  # no value yet: clients see why
            await self.server.write_attribute_value(
                node_id, ua.DataValue(ua.Variant(value, variant_type), StatusCode=ua.StatusCode(status))
            )
        self._nodes[path] = node_id
        return node

    async def _add_analog(self, parent: Node, path: str, measurement: Measurement) -> Node:
        ranged = measurement.low is not None and measurement.high is not None
        node = await self._add_variable(
            parent, path, 0.0, ua.VariantType.Double, measurement.description,
            type_definition=ua.ObjectIds.AnalogUnitRangeType if ranged else ua.ObjectIds.AnalogUnitType,
        )
        if ranged:
            await node.add_property(
                ua.NodeId(f"{ROOT}.{path}.EURange", self.idx), ua.QualifiedName("EURange", 0),
                ua.Variant(ua.Range(Low=measurement.low, High=measurement.high), ua.VariantType.ExtensionObject),
                datatype=ua.NodeId(ua.ObjectIds.Range),
            )
        await node.add_property(
            ua.NodeId(f"{ROOT}.{path}.EngineeringUnits", self.idx), ua.QualifiedName("EngineeringUnits", 0),
            ua.Variant(measurement.unit, ua.VariantType.ExtensionObject),
            datatype=ua.NodeId(ua.ObjectIds.EUInformation),
        )
        return node

    async def _add_method(
        self, parent: Node, path: str, description: str, inputs: Sequence[_Input], action: Action
    ) -> Node:
        node_id = self._node(path)
        arguments = []
        for argument in inputs:
            described = ua.Argument()
            described.Name = argument.name
            described.DataType = ua.NodeId(argument.variant_type.value)
            described.ValueRank = ua.ValueRank.Scalar
            described.ArrayDimensions = []
            described.Description = ua.LocalizedText(argument.description)
            arguments.append(described)
        name = ua.QualifiedName(path.rsplit(".", 1)[-1], self.idx)
        method = await parent.add_method(node_id, name, self._call(path, inputs, action), arguments, [])
        await self.server.write_attribute_value(
            node_id, ua.DataValue(ua.Variant(ua.LocalizedText(description))), ua.AttributeIds.Description
        )
        return method

    async def _add_node(self, item: ua.AddNodesItem) -> Node:
        results = await self.server.iserver.isession.add_nodes([item])
        results[0].StatusCode.check()
        return self.server.get_node(results[0].AddedNodeId)

    # Groups

    async def _show_groups(self, groups: Iterable[RelayGroup], now: datetime) -> None:
        current = {g.group: g for g in groups}
        for number in sorted(set(self._groups) - set(current)):
            await self._remove_group(number)
        for number, group in sorted(current.items()):
            nodes = self._groups.get(number)
            if nodes is None:
                nodes = await self._add_group(group)
            elif nodes.channels != group.channels:
                nodes.channels = group.channels
                await self.server.write_attribute_value(
                    nodes.node.nodeid, ua.DataValue(ua.Variant(ua.LocalizedText(group_title(number, group.channels)))),
                    ua.AttributeIds.DisplayName,
                )
                _LOGGER.info("%s now.", group_title(number, group.channels))
            prefix = f"Group{number}."
            await self._write(prefix + "Channels", list(group.channels), ua.VariantType.UInt32, when=now)
            await self._write(prefix + "On", group.on, ua.VariantType.Boolean, when=now)
            await self._write(prefix + "Mode", selected_mode(group), ua.VariantType.String, when=now)
            await self._write(prefix + "ReportedMode", group.mode.value, ua.VariantType.String, when=now)
            await self._write(prefix + "ModeCause", group.mode_cause or "", ua.VariantType.String, when=now)
            pending = group.mode_pending.value if group.mode_pending is not None else ""
            await self._write(prefix + "PendingMode", pending, ua.VariantType.String, when=now)
            await self._write(prefix + "Locked", group.locked, ua.VariantType.Boolean, when=now)
            await self._write(prefix + "Switchable", group.switchable, ua.VariantType.Boolean, when=now)

    async def _add_group(self, group: RelayGroup) -> _GroupNodes:
        number, relay = group.group, self._relay_node
        assert relay is not None
        path = f"Group{number}"
        node = await self._add_object(
            relay, path, path, group_title(number, group.channels),
            f"Relay group {number}: channels whose relays switch together, with one mode.",
        )
        nodes = _GroupNodes(node, group.channels)
        await self._add_variable(node, f"{path}.Channels", [1], ua.VariantType.UInt32, "The channels in the group.")
        variables = [
            (f"{path}.On", False, ua.VariantType.Boolean, "Whether the group's relays are on (closed)."),
            (f"{path}.Mode", "", ua.VariantType.String,
             "What drives the group, of the modes SetGroupMode chooses: schedule, manual_override or managed. "
             "Empty when it is in none of them; ReportedMode then says why."),
            (f"{path}.ReportedMode", "", ua.VariantType.String,
             "The mode the relay reports: schedule, manual_override, managed, schedule_override, timetable, "
             "local_control, fault or unknown."),
            (f"{path}.ModeCause", "", ua.VariantType.String,
             "Why demand management acted or a protection tripped, such as overvoltage. Empty otherwise."),
            (f"{path}.PendingMode", "", ua.VariantType.String,
             "The mode a mode change is still on its way to. Empty when none is under way."),
            (f"{path}.Locked", False, ua.VariantType.Boolean,
             "True after a protection trip (fault) or a switch on the panel (local_control): the group takes no "
             "command until ReleaseGroup."),
        ]
        for variable_path, value, variant_type, description in variables:
            nodes.historized.append(await self._add_variable(node, variable_path, value, variant_type, description))
        await self._add_variable(
            node, f"{path}.Switchable", False, ua.VariantType.Boolean,
            "Whether SwitchGroup can switch the group: true in manual override and schedule override.",
        )
        if self._relay is not None:
            await self._add_method(
                node, f"{path}.SwitchGroup", "Switch the group on or off. The group must be in manual override.",
                [ON_INPUT], lambda on: self._switch(number, on),
            )
            await self._add_method(
                node, f"{path}.SetGroupMode",
                "Choose what drives the group: schedule, manual_override or managed. A locked group takes no mode "
                "until ReleaseGroup.",
                [MODE_INPUT], lambda mode: self._set_mode(number, mode),
            )
            await self._add_method(
                node, f"{path}.ReleaseGroup",
                "Release a locked group (after a protection trip or a switch on the panel) by putting it in manual "
                "override. Its relays stay as they are. A group that isn't locked stays as it is.",
                [], lambda: self._release(number),
            )
        if self._started:
            await self.server.historize_node_data_change(nodes.historized, period=timedelta(days=1))
        self._groups[number] = nodes
        _LOGGER.info("%s.", group_title(number, group.channels))
        return nodes

    async def _remove_group(self, number: int) -> None:
        nodes = self._groups.pop(number)
        prefix = f"Group{number}."
        paths = [p for p in self._nodes if p.startswith(prefix)]
        # Clients that monitor the group's values see them go, before the nodes do: asyncua doesn't tell them.
        gone = ua.DataValue(StatusCode=ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown))
        for path in paths:
            await self.server.write_attribute_value(self._nodes[path], gone)
        if self._started:
            await self.server.dehistorize_node_data_change(nodes.historized)
        await self.server.delete_nodes([nodes.node], recursive=True)
        for path in paths:
            del self._nodes[path]
            self._values.pop(path, None)
        _LOGGER.info("Group %d has no channels any more, so it was removed.", number)

    # Values

    async def _write(
        self,
        path: str,
        value: Any,
        variant_type: ua.VariantType,
        status: int = GOOD,
        when: datetime | None = None,
    ) -> None:
        node_id = self._nodes.get(path)
        if node_id is None:
            return
        now = datetime.now(timezone.utc)
        data = ua.DataValue(
            ua.Variant(value, variant_type), StatusCode=ua.StatusCode(status), SourceTimestamp=when or now,
            ServerTimestamp=now,
        )
        await self.server.write_attribute_value(node_id, data)
        self._values[path] = (value, variant_type)

    # Methods

    def _call(self, path: str, inputs: Sequence[_Input], action: Action) -> Callable[..., Awaitable[Any]]:
        async def call(parent: ua.NodeId, *arguments: ua.Variant) -> Any:
            if len(arguments) < len(inputs):
                return ua.StatusCode(ua.StatusCodes.BadArgumentsMissing)
            if len(arguments) > len(inputs):
                return ua.StatusCode(ua.StatusCodes.BadTooManyArguments)
            checks = [
                ua.StatusCode(
                    GOOD if a.VariantType == i.variant_type and not a.is_array else ua.StatusCodes.BadTypeMismatch
                )
                for a, i in zip(arguments, inputs, strict=True)
            ]
            if not all(check.is_good() for check in checks):
                result = ua.CallMethodResult()
                result.StatusCode = ua.StatusCode(ua.StatusCodes.BadInvalidArgument)
                result.InputArgumentResults = checks
                return result
            try:
                reading = await action(*(a.Value for a in arguments))
            except Exception as exc:  # every failure becomes the call's status code; the server keeps running
                status = status_for(exc)
                if status == ua.StatusCodes.BadInternalError:
                    _LOGGER.exception("%s failed.", path)
                else:
                    _LOGGER.warning("%s refused: %s", path, exc)
                return ua.StatusCode(status)
            await self.show_reading(reading, time.monotonic())
            return []

        return call

    def _commands(self) -> AsyncSmartRelay:
        assert self._relay is not None
        return self._relay

    async def _switch(self, group: int | None, on: bool) -> RelayReading:
        relay, groups = self._commands(), () if group is None else (group,)
        if on:
            return await relay.turn_on(*groups, timeout=self._command_timeout)
        return await relay.turn_off(*groups, timeout=self._command_timeout)

    async def _set_mode(self, group: int | None, text: str) -> RelayReading:
        mode = parse_mode(text)
        if mode is None:
            names = ", ".join(m.value for m in RelayMode.COMMANDABLE)
            raise ValueError(f"The mode must be {names}, not {text!r}.")
        relay, groups = self._commands(), () if group is None else (group,)
        if mode is RelayMode.MANUAL_OVERRIDE:
            # Manual override also releases a locked group. Releasing a protection trip should be a decision of
            # its own, so here only ReleaseGroup does it, and a client taking control of every group doesn't.
            locked = [g for g in await relay.read_groups() if g.locked and (group is None or g.group == group)]
            if locked:
                listed = ", ".join(f"group {g.group} ({g.mode.value})" for g in locked)
                message = f"Locked: {listed}. ReleaseGroup releases a locked group."
                raise RelayLockedError(message, [g.group for g in locked])
        return await relay.set_mode(mode, *groups, timeout=self._command_timeout)

    async def _release(self, group: int) -> RelayReading:
        relay = self._commands()
        current = await relay.read_groups()
        if not any(g.group == group and g.locked for g in current):
            if not any(g.group == group for g in current):
                raise GroupError(f"Group {group} has no channels, so it doesn't exist.")
            return await relay.read()  # not locked: nothing to release, and its mode stays as it is
        return await relay.set_mode(RelayMode.MANUAL_OVERRIDE, group, timeout=self._command_timeout)
