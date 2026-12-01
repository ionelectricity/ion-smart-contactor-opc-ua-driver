"""How ion-lan's values and errors become OPC UA values, messages and status codes."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from asyncua import ua
from ion_lan import (
    AuthenticationError,
    CommandTimeoutError,
    DeviceBusyError,
    DeviceConnectionError,
    DeviceError,
    DeviceEvent,
    DeviceEventKind,
    DeviceNotReadyError,
    GroupError,
    NoDataError,
    NotSupportedError,
    PowerQualityEvent,
    PowerQualityKind,
    RelayChange,
    RelayChanged,
    RelayGroup,
    RelayLockedError,
    RelayMode,
    RelayModeError,
    TLSError,
)

from ion_opcua.__main__ import main
from ion_opcua.config import ServerConfig
from ion_opcua.server import (
    CHANNEL_MEASUREMENTS,
    VOLT,
    WATT_HOUR,
    RelayServer,
    device_message,
    group_title,
    parse_mode,
    power_quality_message,
    relay_changed_message,
    selected_mode,
    status_for,
)

WHEN = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("text", "mode"),
    [
        ("schedule", RelayMode.SCHEDULE),
        ("SCHEDULE", RelayMode.SCHEDULE),
        ("manual_override", RelayMode.MANUAL_OVERRIDE),
        ("ManualOverride", RelayMode.MANUAL_OVERRIDE),
        ("manual override", RelayMode.MANUAL_OVERRIDE),
        ("manual-override", RelayMode.MANUAL_OVERRIDE),
        (" managed ", RelayMode.MANAGED),
        ("fault", None),
        ("local_control", None),
        ("schedule_override", None),
        ("", None),
        ("unlock", None),
    ],
)
def test_parse_mode(text: str, mode: RelayMode | None) -> None:
    assert parse_mode(text) is mode


def group(mode: RelayMode, cause: str | None = None) -> RelayGroup:
    return RelayGroup(group=1, channels=(1, 2), on=True, pending=None, mode=mode, mode_cause=cause, mode_pending=None)


@pytest.mark.parametrize(
    ("mode", "shown"),
    [
        (RelayMode.SCHEDULE, "schedule"),
        (RelayMode.SCHEDULE_OVERRIDE, "schedule"),
        (RelayMode.MANUAL_OVERRIDE, "manual_override"),
        (RelayMode.MANAGED, "managed"),
        (RelayMode.TIMETABLE, ""),
        (RelayMode.LOCAL_CONTROL, ""),
        (RelayMode.FAULT, ""),
        (RelayMode.UNKNOWN, ""),
    ],
)
def test_selected_mode(mode: RelayMode, shown: str) -> None:
    assert selected_mode(group(mode)) == shown


def test_group_title() -> None:
    assert group_title(1, (1, 2, 3)) == "Group 1: channels 1, 2, 3"
    assert group_title(4, (4,)) == "Group 4: channel 4"


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (RelayModeError("schedule", (1,)), ua.StatusCodes.BadInvalidState),
        (RelayLockedError("locked", (2,)), ua.StatusCodes.BadInvalidState),
        (GroupError("no group 3"), ua.StatusCodes.BadNotFound),
        (CommandTimeoutError("late", (1,)), ua.StatusCodes.BadTimeout),
        (DeviceBusyError("busy"), ua.StatusCodes.BadResourceUnavailable),
        (DeviceNotReadyError("starting"), ua.StatusCodes.BadResourceUnavailable),
        (DeviceConnectionError("gone"), ua.StatusCodes.BadCommunicationError),
        (TLSError("untrusted"), ua.StatusCodes.BadCommunicationError),
        (AuthenticationError("passcode"), ua.StatusCodes.BadCommunicationError),
        (NoDataError("nothing yet"), ua.StatusCodes.BadNoData),
        (NotSupportedError("later"), ua.StatusCodes.BadNotSupported),
        (ValueError("mode"), ua.StatusCodes.BadInvalidArgument),
        (DeviceError("odd answer"), ua.StatusCodes.BadDeviceFailure),
        (RuntimeError("bug"), ua.StatusCodes.BadInternalError),
    ],
)
def test_status_for(error: Exception, status: int) -> None:
    assert status_for(error) == status


def pq(kind: PowerQualityKind, raw: str, voltage: float, duration: float) -> PowerQualityEvent:
    return PowerQualityEvent(
        index=3, time=WHEN, start=WHEN - timedelta(seconds=duration), channel=2, kind=kind, raw_type=raw,
        duration=duration, voltage=voltage, steady_state_change=1.5,
    )


def test_power_quality_messages() -> None:
    assert power_quality_message(pq(PowerQualityKind.DIP, "DIP", 196.0, 0.12)) == (
        "Voltage dip on channel 2: 196 V for 0.12 s"
    )
    assert power_quality_message(pq(PowerQualityKind.SWELL, "SWELL", 262.5, 0.04)) == (
        "Voltage swell on channel 2: 262.5 V for 0.04 s"
    )
    assert power_quality_message(pq(PowerQualityKind.INTERRUPTION, "INTERRUPT", 0.0, 125.0)) == (
        "Interruption on channel 2 for 125 s"
    )
    assert power_quality_message(pq(PowerQualityKind.OTHER, "XYZ", 230.0, 1.5)) == (
        "Voltage event XYZ on channel 2: 230 V for 1.5 s"
    )


def changed(*changes: tuple[int, bool]) -> RelayChanged:
    before = (True, True, False, False)
    after = list(before)
    for channel, on in changes:
        after[channel - 1] = on
    return RelayChanged(
        index=7, time=WHEN, before=before, after=tuple(after),
        changes=tuple(RelayChange(channel=c, on=on) for c, on in changes),
    )


def test_relay_changed_messages() -> None:
    assert relay_changed_message(changed((3, True))) == "Channel 3 switched on"
    assert relay_changed_message(changed((1, False), (2, False))) == "Channels 1 and 2 switched off"
    assert relay_changed_message(changed((3, True), (1, False))) == "Channel 3 switched on; channel 1 switched off"
    assert relay_changed_message(changed()) == "The relay logged its relays' states; none switched"


def test_device_messages() -> None:
    def event(kind: DeviceEventKind, raw: str) -> DeviceEvent:
        return DeviceEvent(index=1, time=WHEN, kind=kind, raw_type=raw, clock_before=None, clock_after=WHEN)

    assert device_message(event(DeviceEventKind.POWER_UP, "POWERUP")) == "The relay powered up"
    assert device_message(event(DeviceEventKind.CLOCK_CHANGED, "TIMECHANGED")) == "The relay's clock was set"
    assert device_message(event(DeviceEventKind.CLOCK_SYNCHRONIZED, "SYNC")) == "The relay's clock was synchronised"
    assert device_message(event(DeviceEventKind.OTHER, "REBOOT")) == "Device event REBOOT"


def test_units_are_unece_codes() -> None:
    assert VOLT.UnitId == 5655636  # "VLT"
    assert WATT_HOUR.UnitId == 5720146  # "WHR"
    assert {m.name for m in CHANNEL_MEASUREMENTS} >= {"Voltage", "Current", "ActivePower", "Frequency"}


def test_a_relay_clock_that_is_wrong(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="ion_opcua.server")
    server = RelayServer(ServerConfig(history_file=str(tmp_path / "history.db")), None)
    recent = WHEN - timedelta(seconds=40)  # a stale reading keeps its own time
    assert server._source_time(recent, WHEN) == recent
    assert server._source_time(datetime(2000, 1, 1, tzinfo=timezone.utc), WHEN) == WHEN  # a clock never set
    assert "The relay's clock says 2000-01-01 00:00:00 UTC" in caplog.text
    assert server._source_time(WHEN + timedelta(hours=1), WHEN) == WHEN
    assert server._source_time(WHEN, WHEN) == WHEN
    assert "The relay's clock is right again." in caplog.text


def test_the_command_line_explains_a_bad_configuration(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(tmp_path / "nothing.ini")]) == 2
    assert "Can't read" in capsys.readouterr().err
