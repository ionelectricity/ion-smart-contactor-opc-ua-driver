"""The server's configuration file: which relay to read, and where the server listens.

    [relay]
    address = 192.168.1.50
    passcode = 12345678

    [server]
    endpoint = opc.tcp://0.0.0.0:4840/freeopcua/server/

Only `address` is required. config.example.ini and the README describe every option.
"""

from __future__ import annotations

import configparser
import math
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

RELAY_MIN_INTERVAL = 3.0  # the relay refreshes its measurements every 3 seconds
DEFAULT_ENDPOINT = "opc.tcp://0.0.0.0:4840/freeopcua/server/"


class ConfigError(ValueError):
    """The configuration can't be used. The message names the file, the section and the option."""


@dataclass(frozen=True)
class RelayConfig:
    address: str
    port: int | None = None
    https: bool | None = None  # None: HTTPS, or plain HTTP when nothing answers on the HTTPS port
    passcode: str | None = None
    ca_cert: str | None = None  # file paths
    verify: bool = True
    client_cert: str | None = None
    client_key: str | None = None
    poll_interval: float = 3.0  # seconds between readings
    events_interval: float = 10.0  # seconds between checks for new events
    command_timeout: float = 10.0  # seconds a switch or a mode change may take


@dataclass(frozen=True)
class ServerConfig:
    endpoint: str = DEFAULT_ENDPOINT
    name: str = "iON Smart Relay"
    history_file: str = "smart_relay_history.db"
    history_days: float = 30.0  # 0 keeps everything
    history_interval: float = 60.0  # seconds between stored measurements of a variable; 0 stores every change
    state_file: str = "sync_state.json"
    read_only: bool = False  # True leaves out the methods that switch the relay and set modes


@dataclass(frozen=True)
class Config:
    relay: RelayConfig
    server: ServerConfig = field(default_factory=ServerConfig)


_RELAY_KEYS = {
    "address", "port", "https", "passcode", "ca_cert", "verify", "client_cert", "client_key",
    "poll_interval", "events_interval", "command_timeout",
}
_SERVER_KEYS = {"endpoint", "name", "history_file", "history_days", "history_interval", "state_file", "read_only"}
_HTTPS = {"auto": None, "on": True, "off": False}


def load_config(path: str) -> Config:
    """Read the configuration file at `path`. Raises ConfigError, saying what is wrong and where."""
    parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#", ";"))
    try:
        with open(path, encoding="utf-8") as file:
            parser.read_file(file)
    except OSError as exc:
        raise ConfigError(f"Can't read {path}: {exc.strerror or exc}") from exc
    except (configparser.Error, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    if parser.defaults():
        raise ConfigError(f"{path}: a [DEFAULT] section isn't supported. Put each option in [relay] or [server].")
    unknown = [section for section in parser.sections() if section not in ("relay", "server")]
    if unknown:
        raise ConfigError(f"{path}, [{unknown[0]}]: unknown section. The sections are [relay] and [server].")
    if not parser.has_section("relay"):
        raise ConfigError(f"{path}: the [relay] section is missing. It needs at least the relay's address.")
    relay = _relay(f"{path}, [relay]", parser["relay"])
    server = _server(f"{path}, [server]", parser["server"]) if parser.has_section("server") else ServerConfig()
    return Config(relay=relay, server=server)


def _relay(where: str, options: configparser.SectionProxy) -> RelayConfig:
    _check_keys(where, options, _RELAY_KEYS)
    address = options.get("address", "").strip()
    if not address:
        raise ConfigError(f"{where}: address is missing. Give the relay's IP address, such as 192.168.1.50.")
    https = options.get("https", "auto").strip().lower()
    if https not in _HTTPS:
        raise ConfigError(f"{where}: https must be auto, on or off, not {https!r}.")
    try:
        verify = options.getboolean("verify", fallback=True)
    except ValueError as exc:
        raise ConfigError(f"{where}: verify must be yes or no.") from exc
    client_cert, client_key = _file(where, options, "client_cert"), _file(where, options, "client_key")
    if client_key and not client_cert:
        raise ConfigError(f"{where}: client_key needs client_cert, the certificate it belongs to.")
    ca_cert = _file(where, options, "ca_cert")
    if ca_cert and not verify:
        raise ConfigError(f"{where}: ca_cert checks the relay's certificate and verify = no doesn't: choose one.")
    return RelayConfig(
        address=address,
        port=_port(where, options),
        https=_HTTPS[https],
        passcode=options.get("passcode", "").strip() or None,
        ca_cert=ca_cert,
        verify=verify,
        client_cert=client_cert,
        client_key=client_key,
        poll_interval=_number(where, options, "poll_interval", 3.0, minimum=RELAY_MIN_INTERVAL),
        events_interval=_number(where, options, "events_interval", 10.0, minimum=RELAY_MIN_INTERVAL),
        command_timeout=_number(where, options, "command_timeout", 10.0, minimum=1.0),
    )


def _server(where: str, options: configparser.SectionProxy) -> ServerConfig:
    _check_keys(where, options, _SERVER_KEYS)
    defaults = ServerConfig()
    endpoint = options.get("endpoint", "").strip() or defaults.endpoint
    parts = urlsplit(endpoint)
    try:
        port = parts.port
    except ValueError:
        port = None
    if parts.scheme != "opc.tcp" or not parts.hostname or port is None:
        raise ConfigError(
            f"{where}: endpoint must look like opc.tcp://0.0.0.0:4840/freeopcua/server/, with a host and a port, "
            f"not {endpoint!r}."
        )
    history_days = _number(where, options, "history_days", defaults.history_days, minimum=0.0, unit="days")
    history_interval = _number(where, options, "history_interval", defaults.history_interval, minimum=0.0)
    try:
        read_only = options.getboolean("read_only", fallback=False)
    except ValueError as exc:
        raise ConfigError(f"{where}: read_only must be yes or no.") from exc
    return ServerConfig(
        endpoint=endpoint,
        name=options.get("name", "").strip() or defaults.name,
        history_file=options.get("history_file", "").strip() or defaults.history_file,
        history_days=history_days,
        history_interval=history_interval,
        state_file=options.get("state_file", "").strip() or defaults.state_file,
        read_only=read_only,
    )


def _check_keys(where: str, options: configparser.SectionProxy, allowed: set[str]) -> None:
    unknown = sorted(set(options) - allowed)
    if unknown:
        raise ConfigError(f"{where}: unknown option {unknown[0]!r}. The options here are {', '.join(sorted(allowed))}.")


def _port(where: str, options: configparser.SectionProxy) -> int | None:
    text = options.get("port", "").strip()
    if not text:
        return None
    if not text.isdigit() or not 1 <= int(text) <= 65535:
        raise ConfigError(f"{where}: port must be a number from 1 to 65535, not {text!r}.")
    return int(text)


def _file(where: str, options: configparser.SectionProxy, key: str) -> str | None:
    path = options.get(key, "").strip()
    if not path:
        return None
    if not os.path.isfile(path):
        raise ConfigError(f"{where}: {key}: there is no file at {path}.")
    return path


def _number(
    where: str, options: configparser.SectionProxy, key: str, default: float, *, minimum: float, unit: str = "seconds"
) -> float:
    text = options.get(key, "").strip()
    if not text:
        return default
    try:
        value = float(text)
    except ValueError as exc:
        raise ConfigError(f"{where}: {key} must be a number of {unit}, not {text!r}.") from exc
    if not (math.isfinite(value) and value >= minimum):
        raise ConfigError(f"{where}: {key} must be at least {minimum:g} {unit if minimum != 1 else unit[:-1]}.")
    return value
