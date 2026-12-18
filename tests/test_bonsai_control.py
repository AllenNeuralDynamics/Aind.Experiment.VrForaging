"""Starting and stopping the Bonsai workflows, against Python servers of their real protocols (no Bonsai).

Each test runs `bonsai_control.run` in the ``acquire`` step of a one-step workflow, so its prompts are asked and
answered as in the launcher.
"""

import json
import time
from pathlib import Path
from typing import Any

import pytest
from aind_behavior_vr_foraging import protocol as vr_protocol
from aind_physiology_fip import protocol as fip_protocol
from clabe.workflow import Run, RunStatus, Workflow
from clabe.workflow.events import StepFailed

from experiments import bonsai_control

from ._fake_bonsai import FakeBonsai
from ._workflow_runner import AnsweringClient, execute

START = bonsai_control.START_PROMPT_FIELD
FIP_FAILED = f"{START}.Fip.failed"
VR_FAILED = f"{START}.VrForaging.failed"


class Rig:
    """A FIP and a VrForaging fake workflow, and the session folder they record into."""

    def __init__(self, tmp_path: Path, **options: dict[str, Any]) -> None:
        self.log: list[str] = []
        self.session_directory = tmp_path / "session"
        self.fip = FakeBonsai("Fip", fip_protocol.FipProtocol, self.log, **options.get("fip", {}))
        self.vr = FakeBonsai("VrForaging", vr_protocol.VrForagingProtocol, self.log, **options.get("vr", {}))

    def workflow(self, *, connect_deadline_s: float = bonsai_control.CONNECT_DEADLINE_S) -> Workflow:
        workflow = Workflow("test-control")

        @workflow.step(cancellable=True)
        async def acquire() -> dict[str, Any]:
            return await bonsai_control.run(
                {"behavior": self.vr, "fip": self.fip},
                [
                    bonsai_control.fip(self.session_directory, address=self.fip.address),
                    bonsai_control.vr_foraging(self.session_directory, address=self.vr.address),
                ],
                connect_deadline_s=connect_deadline_s,
            )

        return workflow

    def run(self, answers: dict[str, Any], **kwargs: Any) -> Any:
        run, client = execute(self.workflow(**kwargs), answers, timeout=30)
        self.asked = client.asked
        return run


def rpc_names(folder: Path) -> list[str]:
    """The requests a recording holds, in order."""
    lines = [json.loads(line) for line in (folder / "rpc.jsonl").read_text(encoding="utf-8").splitlines()]
    return [line["message"]["name"] for line in lines if line["message"]["kind"] == "request"]


def failure(run: Any) -> str:
    return next(e.error for e in run.events.since(0) if isinstance(e, StepFailed))


def test_starts_fip_then_vr_foraging_after_one_question(tmp_path: Path):
    rig = Rig(tmp_path)

    run = rig.run({START: True})

    assert run.status is RunStatus.COMPLETED
    assert rig.asked == [rig.asked[0]] and "Fip then VrForaging" in rig.asked[0]
    assert rig.log == ["Fip Start", "VrForaging Start"]
    assert run.output("acquire") == {"behavior": "VrForaging", "fip": "Fip"}


def test_recordings_land_in_the_modality_folders(tmp_path: Path):
    rig = Rig(
        tmp_path,
        fip={"start_errors": [fip_protocol.NotReady()]},
        vr={"start_errors": [vr_protocol.StartTimedOut(waited_s=60)]},
    )

    rig.run({START: True, FIP_FAILED: "retry", VR_FAILED: "stop", "acquire.failed": "abort"})

    fip_folder = rig.session_directory / "fib" / "Fip"
    vr_folder = rig.session_directory / "behavior" / "VrForaging"
    assert (fip_folder / "protocol.yml").exists() and (vr_folder / "protocol.yml").exists()
    assert rpc_names(fip_folder) == ["Start", "Start", "Stop"]
    assert rpc_names(vr_folder) == ["Start"]


def test_declining_sends_nothing(tmp_path: Path):
    rig = Rig(tmp_path)

    run = rig.run({START: False})

    assert run.status is RunStatus.COMPLETED
    assert rig.log == []
    assert (rig.session_directory / "fib" / "Fip" / "protocol.yml").exists()  # still recorded


def test_already_running_counts_as_started(tmp_path: Path):
    rig = Rig(tmp_path, fip={"running": True})

    run = rig.run({START: True})

    assert run.status is RunStatus.COMPLETED
    assert rig.log == ["Fip Start", "VrForaging Start"]


def test_not_ready_then_retry_starts_fip(tmp_path: Path):
    rig = Rig(tmp_path, fip={"start_errors": [fip_protocol.NotReady()]})

    run = rig.run({START: True, FIP_FAILED: "retry"})

    assert run.status is RunStatus.COMPLETED
    assert any("NotReady" in question for question in rig.asked)
    assert rig.log == ["Fip Start", "Fip Start", "VrForaging Start"]


def test_continuing_without_fip_still_starts_vr_foraging(tmp_path: Path):
    rig = Rig(tmp_path, fip={"start_errors": [fip_protocol.NotReady()]})

    run = rig.run({START: True, FIP_FAILED: "continue"})

    assert run.status is RunStatus.COMPLETED
    assert rig.log == ["Fip Start", "VrForaging Start"]


def test_stop_all_after_vr_foraging_times_out_stops_fip(tmp_path: Path):
    rig = Rig(tmp_path, vr={"start_errors": [vr_protocol.StartTimedOut(waited_s=60)]})

    run = rig.run({START: True, VR_FAILED: "stop", "acquire.failed": "abort"})

    assert run.status is RunStatus.FAILED
    assert any("StartTimedOut" in question and "60" in question for question in rig.asked)
    assert rig.log == ["Fip Start", "VrForaging Start", "Fip Stop"]
    assert "Stopped all after VrForaging did not start" in failure(run)


def test_cancelling_stops_the_started_workflows_last_first(tmp_path: Path):
    rig = Rig(tmp_path, fip={"lifetime": 30}, vr={"lifetime": 30})
    run = Run(rig.workflow())
    AnsweringClient(run, {START: True})
    run.start()
    deadline = time.monotonic() + 20
    while len(rig.log) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)

    run.abort("operator cancelled")

    assert run.wait(30) and run.status is RunStatus.ABORTED
    assert rig.log == ["Fip Start", "VrForaging Start", "VrForaging Stop", "Fip Stop"]


def test_a_server_that_never_answers_fails_after_the_deadline(tmp_path: Path):
    rig = Rig(tmp_path, fip={"serves": False, "lifetime": 30})

    run = rig.run({"acquire.failed": "abort"}, connect_deadline_s=0.5)

    assert run.status is RunStatus.FAILED
    assert f"Fip did not answer at {rig.fip.address} within 0.5 s" in failure(run)
    assert rig.log == []


def test_a_workflow_that_exits_fails_before_the_deadline(tmp_path: Path):
    rig = Rig(tmp_path, fip={"serves": False, "lifetime": 0}, vr={"lifetime": 30})

    run = rig.run({"acquire.failed": "abort"})  # the 60 s deadline would outlast the test's timeout

    assert "Fip exited before its server" in failure(run)


@pytest.mark.parametrize("make", [bonsai_control.vr_foraging, bonsai_control.fip])
def test_start_waits_longer_than_the_workflow(make):
    workflow = make(Path("session"))
    assert workflow.start_timeout_s == {"VrForaging": 120, "Fip": 60}[workflow.name]
