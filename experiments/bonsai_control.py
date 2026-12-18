"""Starts the Bonsai workflows from the launcher, over their sprig protocols.

`run` launches the apps side by side, as clabe's `concurrently` branches, and next to them:

1. waits for every workflow's protocol server to answer, up to `CONNECT_TIMEOUT_S`. If one does not, it warns and
   leaves the workflows to their Start buttons;
2. asks once whether to start them. Declined, nothing is sent: the operator presses the Start buttons;
3. starts FIP, waits `FIP_TO_BEHAVIOR_DELAY_S` after its reply, then starts VrForaging. A Start that fails raises, so
   clabe offers Retry / Abort for the acquisition.

If the acquisition fails or is cancelled, the workflows sent Start are sent Stop (best effort) before the apps close.
Every message is recorded under ``<session>/behavior/Logs/sprig/<protocol>/``, next to the launcher's logs.
"""

import asyncio
import contextlib
import logging
from collections.abc import Mapping
from typing import Any

import sprig
from aind_behavior_vr_foraging.protocol import VrForagingProtocol
from aind_physiology_fip.protocol import FipProtocol
from clabe import ui
from clabe.apps import AindBehaviorServicesBonsaiApp
from clabe.launcher import Launcher
from clabe.workflow import concurrently

logger = logging.getLogger(__name__)

#: The protocol each app serves, by app name, in the order they are started.
PROTOCOLS: dict[str, type[sprig.BaseProtocol]] = {"fip": FipProtocol, "behavior": VrForagingProtocol}
#: Seconds to wait between FIP's Start reply (FIP is then running) and starting VrForaging.
FIP_TO_BEHAVIOR_DELAY_S = 5
#: Seconds to wait for the protocol servers to answer once the apps are launched.
CONNECT_TIMEOUT_S = 60
#: Seconds to wait for a Start reply: longer than the workflows' own start timeouts (VrForaging 60 s, FIP 30 s).
START_TIMEOUT_S = 120
#: Seconds to wait for a Stop reply, so a dead app does not hold up the shutdown.
STOP_TIMEOUT_S = 5

# The protocols give the ports; the apps run on this machine.
ADDRESS = "zmq://localhost"


async def run(launcher: Launcher, apps: Mapping[str, AindBehaviorServicesBonsaiApp]) -> dict[str, Any]:
    """Runs ``apps`` side by side and offers to start their workflows; returns the apps' results by name."""
    # Where `Launcher.copy_logs` puts the launcher's logs ("Behavior/Logs"). Lowercase, as the data transfer only
    # uploads folders named exactly after a modality ("behavior"); Windows paths ignore case, so it is the same folder.
    recordings = launcher.session_directory / "behavior" / "Logs" / "sprig"
    connected: list[tuple[type[sprig.BaseProtocol], sprig.Client]] = []
    recorders: list[sprig.Recorder] = []
    started: list[tuple[type[sprig.BaseProtocol], sprig.Client]] = []

    async def connect_and_start() -> None:
        deadline = asyncio.get_running_loop().time() + CONNECT_TIMEOUT_S
        for name, protocol in PROTOCOLS.items():
            if name not in apps:
                continue
            remaining = max(deadline - asyncio.get_running_loop().time(), 1)
            try:
                client = await sprig.connect(ADDRESS, protocol, timeout=remaining)
            except TimeoutError:
                # Not a reason to stop the session (e.g. the operator chose to continue without a crashed app).
                ui.notify(
                    f"{protocol.__name__} did not answer within {CONNECT_TIMEOUT_S} s; press the Start buttons instead.",
                    ui.MessageLevel.WARNING,
                )
                return
            client.timeout = START_TIMEOUT_S
            connected.append((protocol, client))
            recorder = sprig.Recorder(recordings, append=True)
            recorder.attach(client)
            recorders.append(recorder)

        names = " then ".join(client.manifest.protocol for _, client in connected)
        question = f"Start {names} now? Otherwise, press their Start buttons when ready."
        # In a thread, as clabe asks its own questions from async steps.
        if not await asyncio.to_thread(ui.confirm, question, default=True, field="start_workflows"):
            return

        for protocol, client in connected:
            if started:
                await asyncio.sleep(FIP_TO_BEHAVIOR_DELAY_S)
            started.append((protocol, client))  # before sending: a Start in flight when cancelled still gets Stop
            reply = await client.invoke(protocol.start, protocol.start.request())
            # AlreadyRunning: the operator pressed Start already, which is fine.
            if reply.error is not None and reply.error.code != "AlreadyRunning":
                raise RuntimeError(
                    f"{client.manifest.protocol} did not start: {reply.error.code} {reply.error.message}"
                )
            ui.notify(f"{client.manifest.protocol} started.", ui.MessageLevel.SUCCESS)

    acquisition = asyncio.ensure_future(concurrently(**{name: app.run_async for name, app in apps.items()}))
    control = asyncio.ensure_future(connect_and_start())
    try:
        await asyncio.wait({acquisition, control}, return_when=asyncio.FIRST_COMPLETED)
        if control.done():
            control.result()  # raises if a server did not answer or a Start failed
        # `wait`, not `await acquisition`: being cancelled here must not stop the apps before they are sent Stop.
        await asyncio.wait({acquisition})
        return acquisition.result()
    except BaseException:
        control.cancel()  # so no Start goes out while the others are sent Stop
        await asyncio.wait({control})
        for protocol, client in reversed(started):
            await stop(protocol, client)
        raise
    finally:
        control.cancel()
        acquisition.cancel()
        await asyncio.wait({control, acquisition})
        for recorder in recorders:
            with contextlib.suppress(Exception):
                await recorder.close()
        for _, client in connected:
            with contextlib.suppress(Exception):
                await client.close()


async def stop(protocol: type[sprig.BaseProtocol], client: sprig.Client) -> None:
    """Sends Stop to a workflow. Never raises: a failure is logged."""
    try:
        reply = await asyncio.wait_for(client.invoke(protocol.stop, protocol.stop.request()), STOP_TIMEOUT_S)
    except Exception:
        logger.exception("Could not send Stop to %s", client.manifest.protocol)
        return
    if reply.error is not None and reply.error.code != "NotRunning":
        logger.warning("%s did not stop: %s %s", client.manifest.protocol, reply.error.code, reply.error.message)
