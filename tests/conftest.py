"""Shared test fixtures: a simulated relay, the driver serving it, and an OPC UA client.

The simulator comes with ion-lan's repository (simulator/ion_sim.py), not with its package. The tests find it
through the environment variable ION_LAN_SIMULATOR (the simulator folder or ion_sim.py itself), or next to an
ion-lan installed from a checkout with `pip install -e`. Without it, the tests that need it are skipped.
"""

from __future__ import annotations

import os
import socket
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from asyncua import Client, Node, ua

from ion_opcua.config import Config, RelayConfig, ServerConfig
from ion_opcua.driver import Driver
from ion_opcua.server import NAMESPACE_URI


def _simulator_folder() -> Path | None:
    configured = os.environ.get("ION_LAN_SIMULATOR")
    if configured:
        path = Path(configured)
        return path.parent if path.is_file() else path
    import ion_lan

    candidate = Path(ion_lan.__file__).resolve().parents[3] / "simulator"
    return candidate if (candidate / "ion_sim.py").is_file() else None


SIMULATOR = _simulator_folder()
if SIMULATOR is not None and str(SIMULATOR) not in sys.path:
    sys.path.insert(0, str(SIMULATOR))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="session")
def ion_sim() -> Any:
    return pytest.importorskip("ion_sim", reason="needs ion-lan's simulator: set ION_LAN_SIMULATOR")


@pytest.fixture(scope="session")
def certs(tmp_path_factory: pytest.TempPathFactory, ion_sim: Any) -> Path:
    """A folder with ca.pem, server.pem/.key and client.pem/.key."""
    make_certs = pytest.importorskip("make_certs", reason="needs ion-lan's simulator folder")
    return make_certs.make_certs(tmp_path_factory.mktemp("certs"))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def eventually(check: Callable[[], Awaitable[Any]], timeout: float = 10.0) -> Any:
    """What `check` returns once it is truthy, trying every 0.1 s for `timeout` seconds."""
    import anyio

    deadline = time.monotonic() + timeout
    while True:
        result = await check()
        if result:
            return result
        if time.monotonic() > deadline:
            raise AssertionError(f"Still {result!r} after {timeout:g} s")
        await anyio.sleep(0.1)


@dataclass
class Harness:
    """A running simulator, driver and client."""

    sim: Any
    config: Config
    driver: Driver
    client: Client
    idx: int

    @property
    def device(self) -> Any:
        return self.sim.device

    def node(self, path: str = "") -> Node:
        return self.client.get_node(ua.NodeId(f"SmartRelay.{path}" if path else "SmartRelay", self.idx))

    async def value(self, path: str) -> Any:
        return await self.node(path).read_value()

    async def data(self, path: str) -> ua.DataValue:
        return await self.node(path).read_data_value(raise_on_bad_status=False)

    async def call(self, path: str, *arguments: Any) -> Any:
        parent = path.rsplit(".", 1)[0] if "." in path else ""
        return await self.node(parent).call_method(self.node(path).nodeid, *arguments)

    async def children(self, path: str = "") -> list[str]:
        return [(await child.read_browse_name()).Name for child in await self.node(path).get_children()]

    async def connected(self) -> bool:
        return bool(await self.value("Connected"))

    async def restart(self) -> None:
        """Stop the driver and start a new one with the same configuration and files."""
        with suppress(Exception):
            await self.client.disconnect()
        await self.driver.stop()
        self.driver = Driver(self.config)
        await self.driver.start()
        self.client, self.idx = await connect(self.config)
        await eventually(self.connected)


def make_config(tmp_path: Path, port: int, **relay: Any) -> Config:
    server = ServerConfig(
        endpoint=f"opc.tcp://127.0.0.1:{free_port()}/freeopcua/server/",
        history_file=str(tmp_path / "history.db"),
        state_file=str(tmp_path / "sync_state.json"),
    )
    options = {"port": port, "https": False, "poll_interval": 0.5, "events_interval": 3.0, "command_timeout": 8.0}
    options.update(relay)
    return Config(relay=RelayConfig(address="127.0.0.1", **options), server=server)


async def connect(config: Config) -> tuple[Client, int]:
    client = Client(config.server.endpoint, timeout=30)
    await client.connect()
    return client, await client.get_namespace_index(NAMESPACE_URI)


@pytest.fixture
async def start(tmp_path: Path, ion_sim: Any) -> AsyncIterator[Callable[..., Awaitable[Harness]]]:
    """start(device=None, tls=None, server=None, **relay_options) starts a simulated relay (groups 1,1,1,2 unless
    another device is given), the driver and a client, and waits for the first reading unless the relay is
    unreachable. Everything stops after the test."""
    harnesses: list[Harness] = []
    sims: list[Any] = []

    async def begin(
        device: Any = None, *, tls: Any = None, server: dict[str, Any] | None = None, wait: bool = True,
        **relay: Any,
    ) -> Harness:
        if device is None:
            device = ion_sim.RelayDevice(groups=[1, 1, 1, 2], apply_delay=0.2, refresh=0.5)
        sim = ion_sim.SimServer(device, tls=tls).start()
        sims.append(sim)
        config = make_config(tmp_path, relay.pop("port", sim.port), **relay)
        if server:
            config = replace(config, server=replace(config.server, **server))
        driver = Driver(config)
        await driver.start()
        client, idx = await connect(config)
        harness = Harness(sim, config, driver, client, idx)
        harnesses.append(harness)
        if wait:
            await eventually(harness.connected)
        return harness

    yield begin
    for harness in harnesses:
        with suppress(Exception):
            await harness.client.disconnect()
        await harness.driver.stop()
    for sim in sims:
        sim.stop()
