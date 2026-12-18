"""Starting and stopping the Bonsai workflows from the launcher, over their sprig protocols.

`run` launches the apps (as `concurrently` branches, so a crashed app still offers Retry / Continue / Stop all) and,
next to them, a controller that:

1. waits for each workflow's server to answer. A workflow whose Bonsai process exits is dropped: clabe's own prompt
   for the failed app (Retry / Continue without / Stop all) decides what happens to it;
2. records everything each client sends and receives (requests, replies, heartbeats, events) under
   ``<session>/logs/sprig/<protocol>``, until it ends (the workflows no longer record it);
3. asks the operator once whether to start the workflows; declined, nothing is sent and the buttons work as before;
4. starts them in order (FIP, then VrForaging), each after the previous one replied. A workflow that fails to start
   goes to the operator: Retry start, Continue without starting it (the operator presses its button), or Stop all
   (Stop to whatever started, last started first, then the step fails).

If the step fails or is cancelled while a workflow runs, the started workflows are sent Stop (best effort) before the
apps are stopped, and the original error is raised.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar

import sprig
from aind_behavior_vr_foraging.protocol import VrForagingProtocol
from aind_physiology_fip.protocol import FipProtocol
from clabe import ui
from clabe.workflow import concurrently

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: Seconds to wait for every workflow's server to answer after the apps are launched.
CONNECT_DEADLINE_S = 60.0
#: Seconds one connection attempt waits for the server to describe itself before trying again.
_CONNECT_ATTEMPT_S = 2.0
#: Seconds to wait for the reply to a Stop.
_STOP_TIMEOUT_S = 10.0

VR_FORAGING_ADDRESS = "zmq://localhost:5600"
FIP_ADDRESS = "zmq://localhost:5610"
# The workflows give up on a start after 60 s (VrForaging) and 30 s (FIP) and reply StartTimedOut. The client waits
# twice as long, so that reply always arrives before the client times out.
_VR_FORAGING_START_TIMEOUT_S = 120.0
_FIP_START_TIMEOUT_S = 60.0

START_PROMPT_FIELD = "start_workflows"
RETRY, CONTINUE, STOP_ALL = "retry", "continue", "stop"


class App(Protocol):
    async def run_async(self) -> Any: ...


@dataclass(frozen=True)
class Workflow:
    """A sprig-enabled Bonsai workflow the launcher controls.

    Attributes:
        name: What the operator reads.
        app: The name of the app (its `concurrently` branch) that runs this workflow.
        protocol: The generated sprig protocol class.
        address: Where its server listens (``zmq://host:rpc_port``).
        start_timeout_s: Seconds to wait for the reply to Start.
    """

    name: str
    app: str
    protocol: type[sprig.BaseProtocol]
    address: str
    start_timeout_s: float


def vr_foraging(app: str = "behavior", address: str = VR_FORAGING_ADDRESS) -> Workflow:
    return Workflow(
        name="VrForaging",
        app=app,
        protocol=VrForagingProtocol,
        address=address,
        start_timeout_s=_VR_FORAGING_START_TIMEOUT_S,
    )


def fip(app: str = "fip", address: str = FIP_ADDRESS) -> Workflow:
    return Workflow(
        name="Fip",
        app=app,
        protocol=FipProtocol,
        address=address,
        start_timeout_s=_FIP_START_TIMEOUT_S,
    )


class ControlError(RuntimeError):
    """A workflow could not be controlled: its server never answered, or the operator stopped everything."""


def recordings(session_directory: Path) -> Path:
    """Where the protocol messages of a session are recorded, one folder per protocol."""
    return session_directory / "logs" / "sprig"


async def run(
    apps: Mapping[str, App],
    workflows: Sequence[Workflow],
    session_directory: Path,
    *,
    connect_deadline_s: float = CONNECT_DEADLINE_S,
) -> dict[str, Any]:
    """Runs ``apps`` side by side, starting ``workflows`` in the order given; returns the apps' results by name.

    The messages exchanged with each workflow are recorded under `recordings(session_directory)`.

    It ends when the apps end. Each workflow's ``app`` must be one of ``apps``.
    """
    exited = {name: asyncio.Event() for name in apps}

    def watched(name: str, app: App) -> Any:
        async def branch() -> Any:  # clabe does not expose the process: its run ending is the process exiting
            try:
                return await app.run_async()
            finally:
                exited[name].set()

        return branch

    controller = _Controller(workflows, exited, recordings(session_directory), connect_deadline_s)
    acquisition = asyncio.ensure_future(concurrently(**{name: watched(name, app) for name, app in apps.items()}))
    control = asyncio.ensure_future(controller.connect_and_start())
    try:
        await asyncio.wait({acquisition, control}, return_when=asyncio.FIRST_COMPLETED)
        if not acquisition.done():
            control.result()  # raises when a server never answered within the deadline, or on Stop all
        # The recording goes on until the apps exit. Awaited through `wait`: being cancelled here must not cancel the
        # apps before the workflows are sent Stop.
        await asyncio.wait({acquisition})
        return acquisition.result()
    except BaseException:
        await controller.stop_started()
        raise
    finally:
        for task in (control, acquisition):
            task.cancel()
        await asyncio.wait({control, acquisition})
        await controller.close()


class _Controller:
    def __init__(
        self, workflows: Sequence[Workflow], exited: Mapping[str, asyncio.Event], recordings: Path, deadline_s: float
    ) -> None:
        self.workflows = list(workflows)
        self.exited = exited
        self.recordings = recordings
        self.deadline_s = deadline_s
        self.clients: dict[str, sprig.Client] = {}
        self.recorders: list[sprig.Recorder] = []
        self.started: list[Workflow] = []

    async def connect_and_start(self) -> None:
        deadline = asyncio.get_running_loop().time() + self.deadline_s
        for workflow in list(self.workflows):
            if not await self._connect(workflow, deadline):
                self.workflows.remove(workflow)
        if not self.workflows:
            return
        names = " then ".join(workflow.name for workflow in self.workflows)
        # In a thread, as clabe's own prompts are: a prompt still open when the step is cancelled is left to clabe.
        start = await asyncio.to_thread(
            ui.confirm,
            f"Start {names} now? Otherwise, press their Start buttons when ready.",
            default=True,
            field=START_PROMPT_FIELD,
        )
        if start:
            for workflow in self.workflows:
                await self._start(workflow)

    def _exited(self, workflow: Workflow) -> bool:
        return self.exited[workflow.app].is_set()

    async def _unless_exited(self, workflow: Workflow, call: Awaitable[T]) -> T | None:
        """Awaits ``call``; None if the workflow's app exits first (``call`` is then cancelled)."""
        task = asyncio.ensure_future(call)
        exit = asyncio.ensure_future(self.exited[workflow.app].wait())
        try:
            await asyncio.wait({task, exit}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            exit.cancel()
            task.cancel()  # no effect once done
        return task.result() if task.done() and not task.cancelled() else None

    async def _connect(self, workflow: Workflow, deadline: float) -> bool:
        """Connects to the workflow's server and records it, trying until it answers or ``deadline`` passes.

        False: its app exited first, and the workflow is left to clabe's prompt for the failed app.
        """
        loop = asyncio.get_running_loop()
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ControlError(
                    f"{workflow.name} did not answer at {workflow.address} within {self.deadline_s:g} s."
                )
            try:
                attempt = sprig.connect(workflow.address, workflow.protocol, timeout=min(_CONNECT_ATTEMPT_S, remaining))
                client = await self._unless_exited(workflow, attempt)
            except TimeoutError:
                continue
            if client is None:
                logger.info("%s exited before its server answered; not starting it.", workflow.name)
                return False
            break
        client.timeout = workflow.start_timeout_s
        self.clients[workflow.name] = client
        # Named after the protocol. Appending: a retried acquisition adds a run to the same session's recording.
        recorder = sprig.Recorder(self.recordings, append=True)
        recorder.attach(client)
        self.recorders.append(recorder)
        logger.info("Connected to %s at %s; recording to %s", workflow.name, workflow.address, recorder.path)
        return True

    async def _start(self, workflow: Workflow) -> None:
        """Starts ``workflow``, asking the operator what to do while it fails. Skipped if its app has exited."""
        client = self.clients[workflow.name]
        start = workflow.protocol.start
        while True:
            if workflow not in self.started:
                self.started.append(workflow)  # before sending: a Start in flight when the step is cancelled gets Stop
            reply = await self._unless_exited(workflow, client.invoke(start, start.request()))
            if reply is None:
                self.started.remove(workflow)
                logger.info("%s exited while starting; leaving it to its app's prompt.", workflow.name)
                return
            if reply.error is None or reply.error.code == "AlreadyRunning":
                ui.notify(f"{workflow.name} started.", ui.MessageLevel.SUCCESS)
                return
            error = reply.error.code + (f" {reply.error.data}" if reply.error.data else "")
            choice = await asyncio.to_thread(  # in a thread, as above
                ui.pick,
                f"{workflow.name} did not start: {error} ({reply.error.message}).",
                [
                    ui.Choice(RETRY, "Retry start"),
                    ui.Choice(CONTINUE, "Continue without starting it (press its Start button)"),
                    ui.Choice(STOP_ALL, "Stop all"),
                ],
                allow_none=False,
                field=f"{START_PROMPT_FIELD}.{workflow.name}.failed",
            )
            if choice == RETRY:
                continue
            if choice == CONTINUE:
                self.started.remove(workflow)
                return
            raise ControlError(f"Stopped all after {workflow.name} did not start: {error}")

    async def stop_started(self) -> None:
        """Sends Stop to the workflows started or being started, last first. Never raises."""
        while self.started:
            workflow = self.started.pop()
            stop = workflow.protocol.stop
            try:
                reply = await asyncio.wait_for(
                    self.clients[workflow.name].invoke(stop, stop.request()), _STOP_TIMEOUT_S
                )
            except Exception:
                logger.exception("Could not send Stop to %s", workflow.name)
                continue
            if reply.error is not None and reply.error.code != "NotRunning":
                logger.warning("%s did not stop: %s %s", workflow.name, reply.error.code, reply.error.message)

    async def close(self) -> None:
        for recorder in self.recorders:
            await recorder.close()
        for client in self.clients.values():
            with contextlib.suppress(Exception):
                await client.close()
