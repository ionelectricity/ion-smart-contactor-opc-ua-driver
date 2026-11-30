"""Method calls that take seconds, without holding up a client's other requests.

asyncua's server answers the requests of a connection one after the other. A command to the relay takes up to the
command timeout while the relay confirms it, and meanwhile the client's reads, publish requests and keep-alive
checks would wait too: some clients then decide that the connection is dead, and drop it with the call's answer.
So CallRequests run as tasks next to the connection's other requests. Everything before that, the secure
channel's checks of the message order included, stays in order.
"""

from __future__ import annotations

import asyncio
from typing import Any

import asyncua.server.server as _server_module
from asyncua import Server, ua
from asyncua.server.binary_server_asyncio import BinaryServer, OPCUAProtocol
from asyncua.server.uaprocessor import UaProcessor
from asyncua.ua.ua_binary import nodeid_from_binary

_CALL = ua.NodeId(ua.ObjectIds.CallRequest_Encoding_DefaultBinary)
MAX_CALLS = 8  # calls under way per connection; one more waits in line with the connection's other requests


class _Processor(UaProcessor):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._calls: set[asyncio.Task[Any]] = set()

    async def process_message(self, seqhdr: Any, body: Any) -> Any:
        if len(self._calls) < MAX_CALLS and nodeid_from_binary(body.copy()) == _CALL:
            task = asyncio.create_task(super().process_message(seqhdr, body))
            self._calls.add(task)
            task.add_done_callback(self._calls.discard)
            return True  # the connection carries on; the task sends the call's answer
        return await super().process_message(seqhdr, body)

    async def close(self) -> None:
        for task in list(self._calls):  # the answer can't reach a client that has gone
            task.cancel()
        await super().close()


class _Protocol(OPCUAProtocol):
    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        super().connection_made(transport)
        if self.processor is not None:  # None: the connection was refused
            self.processor = _Processor(self.iserver, self.transport, self.limits)
            self.processor.set_policies(self.policies)


class _BinaryServer(BinaryServer):
    def _make_protocol(self) -> OPCUAProtocol:
        return _Protocol(
            iserver=self.iserver,
            policies=self._policies,
            clients=self.clients,
            closing_tasks=self.closing_tasks,
            limits=self.limits,
        )


class ConcurrentCallServer(Server):
    """An asyncua Server whose method calls don't hold up the other requests of their connection."""

    async def start(self) -> None:
        original = _server_module.BinaryServer
        _server_module.BinaryServer = _BinaryServer  # type: ignore[misc]
        try:
            await super().start()
        finally:
            _server_module.BinaryServer = original  # type: ignore[misc]
