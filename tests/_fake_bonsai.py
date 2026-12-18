"""A stand-in for a sprig-enabled Bonsai workflow: an app whose run serves the workflow's protocol from Python.

Like the real workflow, the server lives as long as the app runs. The app ends shortly after it started the task
(the session "ran"), when it is sent Stop, when it crashes, or after ``lifetime`` seconds if nothing happens.
"""

import asyncio
import socket
import sys
import threading
from typing import Any

import sprig
from pydantic import BaseModel
from sprig.transports.zmq import ZmqServerTransport


def free_port() -> int:
    # The address must be known before the app runs, and sprig's ZMQ server does not report a port bound as 0, so
    # the port is picked here and released; another process could take it first, which is unlikely in tests.
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RequestLog:
    """The requests the fakes received, as ``"<name> <operation>"``; tests can wait for them from another thread."""

    def __init__(self) -> None:
        self.entries: list[str] = []
        self._changed = threading.Condition()

    def append(self, entry: str) -> None:
        with self._changed:
            self.entries.append(entry)
            self._changed.notify_all()

    def wait_for(self, entry: str, timeout: float = 20) -> bool:
        with self._changed:
            return self._changed.wait_for(lambda: entry in self.entries, timeout)


class FakeBonsai:
    """Serves ``protocol`` while it runs, logging each request in ``log``.

    Args:
        start_errors: Declared errors the next Starts reply with, one per Start, before one succeeds.
        start_delay: Seconds Start takes to reply.
        session_s: Seconds the app runs after it started the task.
        running: Whether the task already runs (Start then replies AlreadyRunning).
        serves: False: the workflow never answers (it runs without a server).
        crash_after: Seconds after which the app raises, as a crashed Bonsai would (None: it never crashes).
        lifetime: Seconds the app runs if nothing ends it before.
    """

    def __init__(
        self,
        name: str,
        protocol: type[sprig.BaseProtocol],
        log: RequestLog,
        *,
        start_errors: list[BaseModel] | None = None,
        start_delay: float = 0,
        session_s: float = 0.3,
        running: bool = False,
        serves: bool = True,
        crash_after: float | None = None,
        lifetime: float = 10,
    ) -> None:
        self.name, self.protocol, self.log = name, protocol, log
        self.start_errors = list(start_errors or [])
        self.start_delay, self.session_s, self.running, self.serves = start_delay, session_s, running, serves
        self.crash_after, self.lifetime = crash_after, lifetime
        self.port = free_port()
        self.address = f"zmq://127.0.0.1:{self.port}"
        self.errors = sys.modules[protocol.__module__]  # the generated module: AlreadyRunning, NotRunning, ...

    async def run_async(self) -> str:
        ended = asyncio.Event()
        server = sprig.Server(self.protocol)

        @server.handle(self.protocol.start)
        async def start(request: Any) -> BaseModel:
            self.log.append(f"{self.name} Start")
            await asyncio.sleep(self.start_delay)
            if self.start_errors:
                raise sprig.RpcFault(self.start_errors.pop(0))
            if self.running:
                raise sprig.RpcFault(self.errors.AlreadyRunning())
            self.running = True
            asyncio.get_running_loop().call_later(self.session_s, ended.set)
            return self.protocol.start.reply()

        @server.handle(self.protocol.stop)
        def stop(request: Any) -> BaseModel:
            self.log.append(f"{self.name} Stop")
            ended.set()
            if not self.running:
                raise sprig.RpcFault(self.errors.NotRunning())
            self.running = False
            return self.protocol.stop.reply()

        if self.serves:
            transport = ZmqServerTransport(rpc=f"tcp://127.0.0.1:{self.port}", events=f"tcp://127.0.0.1:{free_port()}")
            await server.start(transport)
        try:
            await asyncio.wait_for(ended.wait(), self.crash_after if self.crash_after is not None else self.lifetime)
        except TimeoutError:
            if self.crash_after is not None:
                raise RuntimeError(f"{self.name} crashed") from None
        finally:
            if self.serves:
                await asyncio.sleep(0.1)  # lets the last reply (e.g. to Stop) leave before the server closes
                await server.stop()
        return self.name
