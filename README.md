# iON Smart Relay OPC UA server

An OPC UA server for one iON Smart Relay on your local network. SCADA systems, HMIs and historians read the relay's measurements, switch its relay groups, and receive its events, with history, over OPC UA.

The server talks to the relay through [ion-lan](#install), the iON library for the local network: plain HTTP or HTTPS, with the relay's passcode and with a client certificate when the relay asks for them. It needs no cloud account and no internet connection.

- **Measurements** of the four channels, as OPC UA analog items with units and ranges.
- **Relay groups** as objects with their state and mode, and methods to switch them, choose their mode and release a lock.
- **Events**: relays switching, voltage events (interruptions, dips, swells) and power-ups, sent to subscribers and kept for HistoryRead. The relay keeps a log of its events, so the server also gets those that happened while it wasn't running.
- **History** of the measurements and states in a local SQLite file.

The repository will be renamed `ion-smart-relay-opc-ua-driver`.

## Install

You need Python 3.10 or newer, on a computer that reaches the relay: a Raspberry Pi in the switchboard, an edge gateway, or the SCADA server itself.

ion-lan isn't on PyPI yet. Until it is, install it from a copy of its repository, then this server from a copy of this one:

```
python3 -m venv /opt/ion-opcua
/opt/ion-opcua/bin/pip install path/to/ion-lan/python
/opt/ion-opcua/bin/pip install path/to/this/repository
```

This installs the `ion-opcua` command, with [asyncua](https://github.com/FreeOpcUa/opcua-asyncio) and ion-lan.

## Run

Copy [config.example.ini](config.example.ini), set the relay's address, and start the server:

```
ion-opcua config.ini
```

It logs to the terminal; `-v` adds debug messages. Ctrl+C or SIGTERM stops it. Connect any OPC UA client, such as UaExpert, to `opc.tcp://<computer>:4840/freeopcua/server/`.

To start it with the computer on Linux, give it a user of its own, and let only root and that user read the configuration, which may hold the relay's passcode:

```
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin ion-opcua
sudo install -d /etc/ion-opcua
sudo install -m 640 -g ion-opcua config.ini /etc/ion-opcua/config.ini
```

and a systemd unit, `/etc/systemd/system/ion-opcua.service`:

```ini
[Unit]
Description=iON Smart Relay OPC UA server
After=network-online.target
Wants=network-online.target

[Service]
User=ion-opcua
ExecStart=/opt/ion-opcua/bin/ion-opcua /etc/ion-opcua/config.ini
StateDirectory=ion-opcua
WorkingDirectory=/var/lib/ion-opcua
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Then `sudo systemctl enable --now ion-opcua`. systemd makes `/var/lib/ion-opcua`, where the history and state files go: relative paths in the configuration are relative to the working directory. Certificate files must be readable by the `ion-opcua` user too.

## Configuration

An INI file with two sections. Only `address` is required.

```ini
[relay]
address = 192.168.1.50
passcode = 12345678

[server]
endpoint = opc.tcp://0.0.0.0:4840/freeopcua/server/
```

`[relay]`: which relay, and how to reach it.

| Option | Default | |
|---|---|---|
| `address` | | The relay's IP address. Its mDNS name works too, but mDNS isn't reliable on every network. |
| `port` | 443 or 80 | When the relay uses another port. |
| `https` | `auto` | `auto`: HTTPS, or plain HTTP when nothing answers on the HTTPS port. `on` never falls back to plain HTTP. `off`: plain HTTP. |
| `passcode` | | The relay's 8-digit passcode, if it asks for one. |
| `ca_cert` | | The certificate authority that signed the relay's HTTPS certificate (a PEM file). The server checks the relay's certificate against it, but not the host name, since the relay is reached by its address. |
| `verify` | `yes` | `no` accepts any HTTPS certificate: for a test bench only. |
| `client_cert`, `client_key` | | A client certificate and its key (PEM files), for a relay that only accepts clients with one (mutual TLS). Leave out `client_key` when the key is in the certificate's file. |
| `poll_interval` | 3 | Seconds between readings, at least 3: the relay refreshes its measurements every 3 seconds. |
| `events_interval` | 10 | Seconds between checks for new events, at least 3. |
| `command_timeout` | 10 | Seconds a switch or a mode change may take before its method fails with BadTimeout. |

`[server]`: the OPC UA side.

| Option | Default | |
|---|---|---|
| `endpoint` | `opc.tcp://0.0.0.0:4840/freeopcua/server/` | Where the server listens. `0.0.0.0` is every network interface; `127.0.0.1` only this computer. |
| `name` | `iON Smart Relay` | The server's application name, and the relay object's display name. |
| `history_file` | `smart_relay_history.db` | The SQLite file with the history. |
| `history_days` | 30 | Days of history to keep; 0 keeps everything. |
| `history_interval` | 60 | Seconds between stored measurements of a variable, so that a month of history stays small; 0 stores every change. On/off states and modes are stored at every change. |
| `state_file` | `sync_state.json` | How far the copy of the relay's event logs has come. Delete it to copy every event the relay still keeps again. |
| `read_only` | `no` | `yes` leaves out the methods, so that no OPC UA client can switch the relay. |

## Address space

Everything is in the namespace `http://ionelectricity.com/UA/SmartRelay/`, with string node IDs that follow the browse path: `ns=2;s=SmartRelay.Channel1.Voltage`. The namespace index is 2 unless the server gains other namespaces; clients should look it up by its URI.

```
Objects
└── SmartRelay                        the relay (display name: the configured name)
    ├── SerialNumber, FirmwareVersion, ControllerVersion
    ├── Connected, Stale
    ├── ActivePower, EnergyImported, EnergyExported     the four channels together
    ├── SwitchAllGroups(On), SetAllGroupsMode(Mode)
    ├── Channel1 … Channel4           measurements of each channel
    └── Group1 … Group4               the relay groups that exist ("Group 1: channels 1, 2, 3")
```

### The relay

| Variable | Type | |
|---|---|---|
| `SerialNumber` | String | As printed on the relay. |
| `FirmwareVersion` | String | The firmware that serves the relay's local API. |
| `ControllerVersion` | String | The firmware of the relay's measuring chip. |
| `Connected` | Boolean | Whether the server reads the relay just now. |
| `Stale` | Boolean | True when the relay's measurements are more than 30 seconds old, which points to a fault in the relay. |
| `ActivePower` | Double, W | Active power of the four channels together; negative while exporting. |
| `EnergyImported`, `EnergyExported` | Double, Wh | The four channels' counters, added up. |

### Channels

`Channel1` to `Channel4`, as on the relay's label. Each has:

| Variable | Type | |
|---|---|---|
| `Voltage` | Double, V | RMS. |
| `Current` | Double, A | RMS. |
| `ActivePower` | Double, W | Negative while the circuit exports, behind a solar inverter for example. |
| `ApparentPower` | Double, VA | |
| `PowerFactor` | Double | -1 to 1, negative while exporting. |
| `Frequency` | Double, Hz | |
| `EnergyImported`, `EnergyExported` | Double, Wh | The channel's counters. |
| `VoltageTHD`, `CurrentTHD` | Double, % | Total harmonic distortion. |
| `RelayOn` | Boolean | Whether the channel's relay is on (closed). |
| `Group` | UInt32 | The relay group the channel is in. |

The numbers are `AnalogUnitRangeType` variables with `EngineeringUnits` (UNECE codes) and, where a range makes sense, `EURange`; the counters are `AnalogUnitType`. Their source timestamp is when the relay measured, unless the relay's clock is clearly wrong (more than five minutes ahead, or more than a day behind): then it is this computer's time, and the log says so once.

### Relay groups

The relay switches its channels in groups: each channel is in one group, the channels of a group switch together, and each group has one mode. An installer sets the groups up; as the relay leaves the factory, each channel is a group of its own. A group exists while at least one channel is in it, so the server shows one to four group objects. When an installer regroups the channels, the server adds and removes group objects as the relay reports them, and updates their display names. The variables of a group that goes away report `BadNodeIdUnknown` first; a client that monitored them subscribes again when the group comes back.

| Variable | Type | |
|---|---|---|
| `Channels` | UInt32[] | The channels in the group. |
| `On` | Boolean | Whether the group's relays are on. |
| `Mode` | String | What drives the group, of the three modes `SetGroupMode` chooses: `schedule`, `manual_override` or `managed`. Empty when the group is in none of them; `ReportedMode` then says why. |
| `ReportedMode` | String | The mode the relay reports (below). |
| `ModeCause` | String | Why demand management acted or a protection tripped, such as `demandcontrol` or `overvoltage`. Empty otherwise. |
| `PendingMode` | String | The mode a mode change is on its way to; empty when none is under way. |
| `Locked` | Boolean | True after a protection trip or a switch on the panel: the group takes no command until it is released. |
| `Switchable` | Boolean | Whether `SwitchGroup` can switch the group now. |

| `ReportedMode` | What drives the group | `Mode` |
|---|---|---|
| `schedule` | The relay's schedule. | `schedule` |
| `manual_override` | Commands: `SwitchGroup` and `SwitchAllGroups`. | `manual_override` |
| `managed` | The relay's demand management, within the limits it was given. | `managed` |
| `schedule_override` | A switch command on top of the schedule, until the schedule's next event. Only on firmware built for it. | `schedule` |
| `timetable` | The measuring chip's own timetable. | empty |
| `local_control` | Someone switched the group by hand on the panel. Locked. | empty |
| `fault` | A protection tripped; `ModeCause` says which. Locked. | empty |
| `unknown` | A mode this server doesn't know. | empty |

### Methods

| Method | On | Arguments | |
|---|---|---|---|
| `SwitchGroup` | each group | `On` (Boolean) | Switch the group on or off. The group must be in manual override. |
| `SetGroupMode` | each group | `Mode` (String) | `schedule`, `manual_override` or `managed`. The case doesn't matter, and `ManualOverride` or `manual override` work too. A locked group takes no mode until it is released. |
| `ReleaseGroup` | each group | none | Release a locked group by putting it in manual override; its relays stay as they are. Check why it locked first: a protection trips for a reason. A group that isn't locked stays as it is. |
| `SwitchAllGroups` | `SmartRelay` | `On` (Boolean) | Every group; each must be in manual override. |
| `SetAllGroupsMode` | `SmartRelay` | `Mode` (String) | Every group. None may be locked. |

A group on its schedule or under demand management ignores switch commands, so put it in manual override first: `SetGroupMode("manual_override")`, then `SwitchGroup(true)`. The relay needs 3 seconds between a mode change and a switch command, and the server waits for them. Only `ReleaseGroup` releases a locked group, so that a client taking control of every group can't clear a protection trip by the way.

The methods return once the relay reports the change, which takes a second or two, and up to `command_timeout` seconds. **Give your client a call timeout of at least `command_timeout` plus 5 seconds: 15 seconds with the default.** The server answers the client's other requests meanwhile. The variables show the new state as soon as a method returns.

When a method can't do what it was asked, it sends nothing to the relay where it can tell beforehand, and answers with a status code:

| Status code | Why |
|---|---|
| `BadInvalidState` | The group's mode doesn't take the command: it follows its schedule or demand management, a mode change is still under way, or it is locked and the command isn't `ReleaseGroup`. Also when the relay refused a mode change. |
| `BadInvalidArgument` | A mode other than the three, or an argument of the wrong type (`BadTypeMismatch` in the argument's result). |
| `BadArgumentsMissing`, `BadTooManyArguments` | The number of arguments. |
| `BadTimeout` | The relay took the command but didn't report the change within `command_timeout`. It may still carry it out. |
| `BadNotFound` | The group stopped existing: an installer regrouped the channels. |
| `BadCommunicationError` | The relay can't be reached, or refused the passcode or the client certificate. |
| `BadResourceUnavailable` | The relay is busy, or still starting. Try again in a few seconds. |
| `BadNoData` | The relay has no data for the request yet. |
| `BadNotSupported` | The relay's firmware doesn't offer this over the local network yet. |
| `BadDeviceFailure` | The relay reported an error. |
| `BadInternalError` | A bug in the server; the log has the details. |

The server log has the reason in full.

### Events

The `SmartRelay` object emits the relay's events, and the `Server` object reports them too, for clients that subscribe there. Each event type is a subtype of `SmartRelayEventType` (a `BaseEventType` with `RecordIndex`, the record's number in the relay's event log).

| Event type | Fields | |
|---|---|---|
| `PowerQualityEventType` | `Kind`: `interruption`, `dip`, `swell`, `rapid_voltage_change` or `other`. `Channel` (1 to 4). `StartTime`. `DurationMs`. `Voltage` (V): the residual voltage of a dip or an interruption, the peak of a swell, the largest change of a rapid voltage change. `SteadyStateChange` (V): the difference between the steady voltages before and after. | A voltage event on one channel. `SourceNode` is the channel's object. `Severity` 800 for an interruption, 700 for a dip or a swell, 500 otherwise. |
| `RelayChangedEventType` | `Before`, `After` (Boolean[4], channel 1 first). | Relays switched, for whatever reason: a command, the schedule, demand management or a protection. `Severity` 300. |
| `DeviceEventType` | `Kind`: `power_up`, `clock_changed`, `clock_synchronized` or `other`. `ClockBefore`, `ClockAfter`: the relay's clock before and after, or a null DateTime when the relay didn't log it. | `Severity` 500 for a power-up, 300 otherwise. |

`Time` is when the event happened on the relay (when it ended, for a voltage event), and `ReceiveTime` when the server got it. `Message` describes the event, such as "Voltage dip on channel 2: 196 V for 0.12 s" or "Channels 1, 2 and 3 switched off".

The relay logs every event, and the server copies its logs in order: it stores each event in the history, sends it to subscribers, and saves how far it has come in the state file. After a restart it carries on with the next event, including those that happened while it wasn't running. On its first start it copies every event the relay still keeps, up to 4096 system events and 1024 voltage events, and subscribers get those too: their `Time` says when they happened.

### History

`HistoryRead` with raw values works on every variable listed above except the identity strings, the channels' `Group`, and the groups' `Channels` and `Switchable`. Event history is read from the `SmartRelay` object; asyncua applies an event filter's select clauses but not its where clause, so filter by `EventType` on the client.

### Status codes of the values

| Status code | When |
|---|---|
| `BadWaitingForInitialData` | The server hasn't read the relay yet since it started. |
| `BadCommunicationError` | The server can't read the relay just now (`Connected` is false). As OPC UA has it, the value is then null. |
| `UncertainLastUsableValue` | On the measurements, while `Stale` is true. |

## Security

The server offers OPC UA without encryption and accepts anonymous clients, so anyone who reaches its endpoint can read the relay and, through the methods, switch it. Run it on a network you trust, let a firewall decide who reaches port 4840, listen only on the interface the SCADA system uses, or set `read_only = yes`.

## Changes OPC UA clients will notice

This version replaces the driver's earlier one, which read the relay over its first local API. Clients set up for the earlier one need changing:

- **Names.** The namespace URI is now `http://ionelectricity.com/UA/SmartRelay/`, and the server, the objects, the node IDs, the event types and the history file have new names (above). The earlier history file isn't read; to copy again the events that the relay still keeps into the new one, delete `sync_state.json` before the first start.
- **Types.** Measurements are Double instead of Float, and `AnalogUnitRangeType` or `AnalogUnitType` instead of `AnalogItemType`.
- **Configuration.** An INI file given on the command line replaces the settings in the source code. HTTPS, the passcode and client certificates now work.
- **Relay groups instead of lines.** The relay now switches its channels in groups, so the switch and mode methods belong to the group objects: `SwitchGroup`, `SetGroupMode` and `ReleaseGroup`, and `SwitchAllGroups` and `SetAllGroupsMode` on the relay. `SetRelayState(LineIndex, State)`, `SetManualMode(LineIndex, State)`, `SetAllRelaysState(State)` and each line's `ManualMode` are gone. Each channel's `RelayState` is now `RelayOn`.
- **A switch that would do nothing is refused.** Switching a group on its schedule answers `BadInvalidState`. Before, the call reported success and the relay ignored it.
- **Methods wait for the relay.** They return once the relay reports the change, so clients need a call timeout of at least 15 seconds.
- **Locks.** A locked group takes no other mode until `ReleaseGroup`, not even manual override from `SetGroupMode` or `SetAllGroupsMode`.
- **Events.** Channels are numbered 1 to 4, as everywhere else in the address space; the earlier events counted from 0. The power-quality `Value` is now `Voltage`, in volts: the earlier value was the voltage divided by 100, by mistake. Its `EventTypeString` is now `Kind`, with the names above. The system event's `EventTypeString`, `StateValue`, `OldValue` and `NewValue` are replaced by the readable fields of `RelayChangedEventType` and `DeviceEventType`. Events now also reach subscribers as they happen; before, they only went to the history.
- **The state file carries on.** `sync_state.json` keeps its two keys, so the server goes on from where the earlier one stopped, and no event is copied twice.
- **New values**: apparent power, power factor, energy counters and harmonic distortion per channel, the relay's totals and identity, and `Connected` and `Stale`. Values that the server can't read carry `BadCommunicationError` instead of keeping their last value with a good status. Source timestamps are this computer's time while the relay's clock is clearly wrong.
- **History** keeps a measurement once a minute by default (`history_interval`), and on/off and mode changes as they happen.

## Development

```
python3 -m venv .venv
.venv/bin/pip install -e path/to/ion-lan/python -e ".[test]"
.venv/bin/python -m pytest
```

Most tests start ion-lan's relay simulator and the server on free local ports, and use an asyncua client. The simulator comes with ion-lan's repository, not with its package: the tests find it next to an ion-lan installed with `pip install -e` from a copy of its repository, or through `ION_LAN_SIMULATOR` (the path of its `simulator` folder). Without it, those tests are skipped. The HTTPS tests make throwaway certificates with the `cryptography` package.

## Licence

AGPL-3.0-only. See [LICENSE](LICENSE).
