"""The configuration file."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from ion_opcua.config import Config, ConfigError, RelayConfig, ServerConfig, load_config


def write(tmp_path: Path, text: str) -> str:
    path = tmp_path / "config.ini"
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return str(path)


def test_the_smallest_configuration(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, "[relay]\naddress = 192.168.1.50\n"))
    assert config == Config(relay=RelayConfig(address="192.168.1.50"), server=ServerConfig())
    assert config.server.endpoint == "opc.tcp://0.0.0.0:4840/freeopcua/server/"
    assert config.server.state_file == "sync_state.json"


def test_every_option(tmp_path: Path) -> None:
    for name in ("ca.pem", "client.pem", "client.key"):
        (tmp_path / name).write_text("-----BEGIN-----\n", encoding="utf-8")
    path = write(tmp_path, f"""
        [relay]
        address = 192.168.1.51
        port = 8443
        https = on
        passcode = 12345678   ; a comment
        ca_cert = {tmp_path / "ca.pem"}
        verify = yes
        client_cert = {tmp_path / "client.pem"}
        client_key = {tmp_path / "client.key"}
        poll_interval = 5
        events_interval = 6
        command_timeout = 12.5

        [server]
        endpoint = opc.tcp://127.0.0.1:4841/
        name = Plant room relay
        history_file = /var/lib/ion-opcua/history.db
        history_days = 0
        history_interval = 0
        state_file = /var/lib/ion-opcua/sync_state.json
        read_only = yes
        """)
    assert load_config(path) == Config(
        relay=RelayConfig(
            address="192.168.1.51", port=8443, https=True, passcode="12345678", ca_cert=str(tmp_path / "ca.pem"),
            verify=True, client_cert=str(tmp_path / "client.pem"), client_key=str(tmp_path / "client.key"),
            poll_interval=5.0, events_interval=6.0, command_timeout=12.5,
        ),
        server=ServerConfig(
            endpoint="opc.tcp://127.0.0.1:4841/", name="Plant room relay", history_file="/var/lib/ion-opcua/history.db",
            history_days=0.0, history_interval=0.0, state_file="/var/lib/ion-opcua/sync_state.json", read_only=True,
        ),
    )


def test_verify_off(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, "[relay]\naddress = a\nverify = no\n")).relay.verify is False


def test_https(tmp_path: Path) -> None:
    for text, https in (("auto", None), ("on", True), ("off", False), ("OFF", False)):
        path = write(tmp_path, f"[relay]\naddress = a\nhttps = {text}\n")
        assert load_config(path).relay.https is https


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "the [relay] section is missing"),
        ("[relay]\n", "address is missing"),
        ("[relay]\naddress = a\n[relays]\n", "[relays]: unknown section"),
        ("[relay]\naddress = a\nhost = b\n", "unknown option 'host'"),
        ("[DEFAULT]\nport = 80\n[relay]\naddress = a\n", "[DEFAULT] section isn't supported"),
        ("[relay]\naddress = a\nport = 0\n", "port must be a number from 1 to 65535"),
        ("[relay]\naddress = a\nport = http\n", "port must be a number from 1 to 65535"),
        ("[relay]\naddress = a\nhttps = yes\n", "https must be auto, on or off"),
        ("[relay]\naddress = a\nverify = maybe\n", "verify must be yes or no"),
        ("[relay]\naddress = a\nca_cert = /nowhere/ca.pem\n", "ca_cert: there is no file at /nowhere/ca.pem"),
        ("[relay]\naddress = a\npoll_interval = 1\n", "poll_interval must be at least 3 seconds"),
        ("[relay]\naddress = a\nevents_interval = soon\n", "events_interval must be a number of seconds"),
        ("[relay]\naddress = a\ncommand_timeout = nan\n", "command_timeout must be at least 1 second."),
        ("[relay]\naddress = a\n[server]\nendpoint = http://0.0.0.0:4840/\n", "endpoint must look like"),
        ("[relay]\naddress = a\n[server]\nendpoint = opc.tcp://0.0.0.0/\n", "with a host and a port"),
        ("[relay]\naddress = a\n[server]\nhistory_days = -1\n", "history_days must be at least 0 days"),
        ("[relay]\naddress = a\n[server]\nport = 4840\n", "unknown option 'port'"),
        ("[relay]\naddress = a\n[server]\nread_only = perhaps\n", "read_only must be yes or no"),
        ("[relay]\naddress = a\n[server]\nhistory_interval = -5\n", "history_interval must be at least 0 seconds"),
    ],
)
def test_mistakes_are_explained(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(ConfigError) as caught:
        load_config(write(tmp_path, text))
    assert message in str(caught.value)
    assert str(tmp_path / "config.ini") in str(caught.value)


def test_a_client_key_needs_its_certificate(tmp_path: Path) -> None:
    (tmp_path / "client.key").write_text("key", encoding="utf-8")
    path = write(tmp_path, f"[relay]\naddress = a\nclient_key = {tmp_path / 'client.key'}\n")
    with pytest.raises(ConfigError, match="client_key needs client_cert"):
        load_config(path)


def test_a_certificate_authority_with_verify_off(tmp_path: Path) -> None:
    (tmp_path / "ca.pem").write_text("-----BEGIN-----\n", encoding="utf-8")
    path = write(tmp_path, f"[relay]\naddress = a\nca_cert = {tmp_path / 'ca.pem'}\nverify = no\n")
    with pytest.raises(ConfigError, match="verify = no doesn't: choose one"):
        load_config(path)


def test_the_command_line_explains_what_ion_lan_refuses(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from ion_opcua.__main__ import main

    (tmp_path / "ca.pem").write_text("not a certificate\n", encoding="utf-8")
    path = write(tmp_path, f"[relay]\naddress = 192.168.1.50\nca_cert = {tmp_path / 'ca.pem'}\n")
    assert main([path]) == 2
    error = capsys.readouterr().err
    assert error.startswith(f"ion-opcua: {path}, [relay]: ")
    assert "Traceback" not in error


def test_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Can't read"):
        load_config(str(tmp_path / "nothing.ini"))


def test_the_example_configuration_loads() -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.ini"
    config = load_config(str(example))
    assert config.relay.address == "192.168.1.50"
    assert config.server == ServerConfig()
