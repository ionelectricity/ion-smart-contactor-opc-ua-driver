"""ion-opcua CONFIG: run the OPC UA server for the relay that the configuration file names."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from contextlib import suppress

from ion_lan import IonLanError

from . import __version__
from .config import ConfigError, load_config
from .driver import Driver
from .state import StateError


async def serve(driver: Driver) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError, RuntimeError):  # Windows: Ctrl+C raises KeyboardInterrupt instead
            loop.add_signal_handler(signum, stop.set)
    await driver.run(stop)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ion-opcua", description="An OPC UA server for one iON Smart Relay on the local network."
    )
    parser.add_argument("config", help="the configuration file; config.example.ini describes it")
    parser.add_argument("-v", "--verbose", action="store_true", help="log debug messages too")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    for chatty in ("asyncua", "httpx"):  # their info messages describe every request
        logging.getLogger(chatty).setLevel(logging.WARNING)
    try:
        config = load_config(args.config)
        driver = Driver(config)  # ion-lan checks the relay's settings: the address, the certificates
    except ConfigError as exc:
        print(f"ion-opcua: {exc}", file=sys.stderr)
        return 2
    except (ValueError, IonLanError) as exc:
        print(f"ion-opcua: {args.config}, [relay]: {exc}", file=sys.stderr)
        return 2
    try:
        asyncio.run(serve(driver))
    except KeyboardInterrupt:
        pass
    except (StateError, OSError) as exc:
        print(f"ion-opcua: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
