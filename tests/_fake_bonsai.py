"""A stand-in for a sprig-enabled Bonsai workflow: an app whose run serves the workflow's protocol from Python.

Like the real workflow, the server lives as long as the app runs: it starts with ``run_async`` and stops when the app
exits (after ``lifetime`` seconds, or once it is sent Stop).
"""

import asyncio
import socket
import sys
from typing import Any

import sprig
from pydantic import BaseModel
from sprig.transports.zmq import ZmqServerTransport


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeBonsai:
    """Serves ``protocol`` while it runs, logging each request as ``"<name> <operation>"`` in ``log``.

    Args:
        start_errors: Declared errors the next Starts reply with, one per Start, before one succeeds.
        running: Whether the task already runs (Start then replies AlreadyRunning).
        serves: False: the workflow never answers (it runs ``lifetime`` seconds without a server).
        lifetime: Seconds the app runs, unless it is sent Stop first.
    """

    def __init__(
        self,
        name: str,
        protocol: type[sprig.BaseProtocol],
        log: list[str],
        *,
        start_errors: list[BaseModel] | None = None,
        running: bool = False,
        serves: bool = True,
        lifetime: float = 1.0,
    ) -> None:
        self.name, self.protocol, self.log = name, protocol, log
        self.start_errors = list(start_errors or [])
        self.running, self.serves, self.lifetime = running, serves, lifetime
        self.port = free_port()
        self.address = f"zmq://127.0.0.1:{self.port}"
        self.errors = sys.modules[protocol.__module__]  # the generated module: AlreadyRunning, NotRunning, ...

    async def run_async(self) -> str:
        if not self.serves:
            await asyncio.sleep(self.lifetime)
            return self.name
        stopped = asyncio.Event()
        server = sprig.Server(self.protocol)

        @server.handle(self.protocol.start)
        def start(request: Any) -> BaseModel:
            self.log.append(f"{self.name} Start")
            if self.start_errors:
                raise sprig.RpcFault(self.start_errors.pop(0))
            if self.running:
                raise sprig.RpcFault(self.errors.AlreadyRunning())
            self.running = True
            return self.protocol.start.reply()

        @server.handle(self.protocol.stop)
        def stop(request: Any) -> BaseModel:
            self.log.append(f"{self.name} Stop")
            if not self.running:
                raise sprig.RpcFault(self.errors.NotRunning())
            self.running = False
            stopped.set()
            return self.protocol.stop.reply()

        await server.start(
            ZmqServerTransport(rpc=f"tcp://127.0.0.1:{self.port}", events=f"tcp://127.0.0.1:{free_port()}")
        )
        try:
            await asyncio.wait_for(stopped.wait(), self.lifetime)
        except TimeoutError:
            pass
        finally:
            await server.stop()
        return self.name
