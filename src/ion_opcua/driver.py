"""The driver: reads the relay through ion-lan and keeps the OPC UA server up to date.

Two loops run next to the server. One reads the relay every poll_interval seconds and shows the reading. The
other follows the relay's event logs with ion-lan's events(), publishes each event and saves the cursor to the
state file, so that a restarted server carries on where it stopped.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable

from ion_lan import AsyncSmartRelay, DeviceBusyError, DeviceConnectionError, EventCursor, IonLanError, NoDataError

from .config import Config
from .server import RelayServer
from .state import load_cursor, save_cursor

_LOGGER = logging.getLogger(__name__)

TRANSIENT = (DeviceConnectionError, DeviceBusyError, NoDataError)  # the next poll may well succeed
RETRY_AFTER_FAILURE = 30.0  # seconds before trying again after an error that waiting may not fix


class Driver:
    """One relay and its OPC UA server. start() and stop(), or run() until an event is set."""

    def __init__(self, config: Config) -> None:
        relay = config.relay
        self.config = config
        self.relay = AsyncSmartRelay(
            relay.address,
            port=relay.port,
            https=relay.https,
            passcode=relay.passcode,
            ca_cert=relay.ca_cert,
            verify=relay.verify,
            client_cert=relay.client_cert,
            client_key=relay.client_key,
        )
        self.server = RelayServer(
            config.server, None if config.server.read_only else self.relay, command_timeout=relay.command_timeout
        )
        self._tasks: list[asyncio.Task[None]] = []
        self._cursor: EventCursor | None = None

    async def start(self) -> None:
        """Start the OPC UA server and the two loops. Raises StateError for a damaged state file, and OSError
        when the server can't listen on its endpoint or open its history file."""
        self._cursor = load_cursor(self.config.server.state_file) or EventCursor(0, 0)
        await self.server.start()
        _LOGGER.info("OPC UA server listening at %s, for the relay at %s.", self.server.endpoint, self.relay.host)
        self._tasks = [
            asyncio.create_task(self._poll(), name="ion-opcua readings"),
            asyncio.create_task(self._follow_events(), name="ion-opcua events"),
        ]

    async def stop(self) -> None:
        """Stop the loops, then the server (which ends the method calls under way), then the relay's client."""
        for task in self._tasks:
            task.cancel()
        results = await asyncio.gather(*self._tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                _LOGGER.error("A loop of the driver had stopped: %r", result)
        self._tasks = []
        try:
            await self.server.stop()
        finally:
            await self.relay.aclose()

    async def run(self, stop: asyncio.Event) -> None:
        """Serve until `stop` is set."""
        await self.start()
        try:
            await stop.wait()
        finally:
            await self.stop()

    async def _poll(self) -> None:
        interval = self.config.relay.poll_interval
        failing = False
        need_info = True
        while True:
            started = time.monotonic()
            delay = interval
            try:
                if need_info:
                    await self.server.show_info(await self.relay.info())
                    need_info = False
                reading = await self.relay.read()
            except IonLanError as exc:
                transient = isinstance(exc, TRANSIENT)
                if not failing:
                    level = logging.WARNING if transient else logging.ERROR
                    _LOGGER.log(level, "Can't read the relay at %s: %s", self.relay.host, exc)
                failing, need_info = True, True
                await self._show(self.server.show_offline())
                delay = interval if transient else max(interval, RETRY_AFTER_FAILURE)
            except Exception:  # a bug: log it, and keep serving
                _LOGGER.exception("Reading the relay at %s failed.", self.relay.host)
                failing, need_info = True, True
                await self._show(self.server.show_offline())
                delay = max(interval, RETRY_AFTER_FAILURE)
            else:
                if failing:
                    _LOGGER.info("Reading the relay at %s again.", self.relay.host)
                    failing = False
                await self._show(self.server.show_reading(reading, started))
            await asyncio.sleep(max(0.0, started + delay - time.monotonic()))

    async def _show(self, update: Awaitable[None]) -> None:
        """Update the address space. A failure there (a bug, a full disk) is logged, and the loop goes on."""
        try:
            await update
        except Exception:
            _LOGGER.exception("Couldn't update the OPC UA values.")

    async def _follow_events(self) -> None:
        interval = self.config.relay.events_interval
        state_file = self.config.server.state_file
        save_failed = False
        while True:
            try:
                async for event in self.relay.events(self._cursor, interval):
                    await self.server.publish_event(event)
                    self._cursor = event.cursor
                    try:
                        save_cursor(state_file, event.cursor)
                    except OSError as exc:
                        if not save_failed:
                            _LOGGER.error("Can't save how far the events have come to %s: %s", state_file, exc)
                        save_failed = True
                    else:
                        save_failed = False
            except IonLanError as exc:  # errors that ion-lan doesn't wait out, such as a refused passcode
                _LOGGER.error("Can't read the relay's events: %s. Trying again in %g s.", exc, RETRY_AFTER_FAILURE)
            except Exception:
                _LOGGER.exception("Following the relay's events failed. Trying again in %g s.", RETRY_AFTER_FAILURE)
            await asyncio.sleep(RETRY_AFTER_FAILURE)
