"""Starting and stopping the Bonsai workflows, against Python servers of their real protocols (no Bonsai).

Each test runs `bonsai_control.run` in the ``acquire`` step of a one-step workflow, so its prompts are asked and
answered as in the launcher.
"""

import json
from pathlib import Path
from typing import Any

import pytest
import sprig
from aind_behavior_vr_foraging import protocol as vr_protocol
from aind_physiology_fip import protocol as fip_protocol
from clabe.workflow import Run, RunStatus, Workflow
from clabe.workflow.events import StepFailed

from experiments import bonsai_control

from ._fake_bonsai import FakeBonsai, RequestLog
from ._workflow_runner import AnsweringClient, execute

START = bonsai_control.START_PROMPT_FIELD
FIP_FAILED = f"{START}.Fip.failed"
VR_FAILED = f"{START}.VrForaging.failed"


class Rig:
    """A FIP and a VrForaging fake workflow, and the session folder they record into."""

    def __init__(self, tmp_path: Path, **options: dict[str, Any]) -> None:
        self.requests = RequestLog()
        self.log = self.requests.entries
        self.session_directory = tmp_path / "session"
        self.fip = FakeBonsai("Fip", fip_protocol.FipProtocol, self.requests, **options.get("fip", {}))
        self.vr = FakeBonsai("VrForaging", vr_protocol.VrForagingProtocol, self.requests, **options.get("vr", {}))

    def workflow(self, *, connect_deadline_s: float = bonsai_control.CONNECT_DEADLINE_S) -> Workflow:
        workflow = Workflow("test-control")

        @workflow.step(cancellable=True)
        async def acquire() -> dict[str, Any]:
            return await bonsai_control.run(
                {"behavior": self.vr, "fip": self.fip},
                [
                    bonsai_control.fip(address=self.fip.address),
                    bonsai_control.vr_foraging(address=self.vr.address),
                ],
                self.session_directory,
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


def test_recordings_land_in_logs_sprig_with_every_request(tmp_path: Path):
    rig = Rig(
        tmp_path,
        fip={"start_errors": [fip_protocol.NotReady()]},
        vr={"start_errors": [vr_protocol.StartTimedOut(waited_s=60)]},
    )

    rig.run({START: True, FIP_FAILED: "retry", VR_FAILED: "stop", "acquire.failed": "abort"})

    fip_folder = rig.session_directory / "logs" / "sprig" / "Fip"
    vr_folder = rig.session_directory / "logs" / "sprig" / "VrForaging"
    assert (fip_folder / "protocol.yml").exists() and (vr_folder / "protocol.yml").exists()
    assert rpc_names(fip_folder) == ["Start", "Start", "Stop"]
    assert rpc_names(vr_folder) == ["Start", "Stop"]
    assert (fip_folder / "lifecycle.jsonl").exists()  # the channels are recorded too


def test_a_second_acquisition_in_the_session_appends_to_its_recording(tmp_path: Path):
    Rig(tmp_path).run({START: True})
    run = Rig(tmp_path).run({START: True})  # e.g. the acquisition retried: same session folder, new apps

    assert run.status is RunStatus.COMPLETED
    recording = sprig.open_recording(tmp_path / "session" / "logs" / "sprig" / "Fip")
    assert len(recording.runs()) == 2
    assert rpc_names(recording.path) == ["Start", "Start"]


def test_declining_sends_nothing(tmp_path: Path):
    rig = Rig(tmp_path, fip={"lifetime": 1}, vr={"lifetime": 1})

    run = rig.run({START: False})

    assert run.status is RunStatus.COMPLETED
    assert rig.log == []
    assert (rig.session_directory / "logs" / "sprig" / "Fip" / "protocol.yml").exists()  # still recorded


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
    # VrForaging is sent Stop too: a start that timed out may have left it half started.
    assert rig.log == ["Fip Start", "VrForaging Start", "VrForaging Stop", "Fip Stop"]
    assert "Stopped all after VrForaging did not start" in failure(run)


def cancel_once(rig: Rig, request: str) -> Run:
    """Runs the workflow, agreeing to start, and aborts it once a fake received ``request``."""
    run = Run(rig.workflow())
    AnsweringClient(run, {START: True})
    run.start()
    assert rig.requests.wait_for(request)
    run.abort("operator cancelled")
    assert run.wait(30)
    return run


def test_cancelling_stops_the_started_workflows_last_first(tmp_path: Path):
    rig = Rig(tmp_path, fip={"session_s": 30}, vr={"session_s": 30})

    run = cancel_once(rig, "VrForaging Start")

    assert run.status is RunStatus.ABORTED
    assert rig.log == ["Fip Start", "VrForaging Start", "VrForaging Stop", "Fip Stop"]


def test_cancelling_during_a_slow_start_stops_that_workflow(tmp_path: Path):
    rig = Rig(tmp_path, fip={"start_delay": 30})

    run = cancel_once(rig, "Fip Start")

    assert run.status is RunStatus.ABORTED
    assert rig.log == ["Fip Start", "Fip Stop"]


def test_a_server_that_never_answers_fails_after_the_deadline(tmp_path: Path):
    rig = Rig(tmp_path, fip={"serves": False, "lifetime": 30})

    run = rig.run({"acquire.failed": "abort"}, connect_deadline_s=0.5)

    assert run.status is RunStatus.FAILED
    assert f"Fip did not answer at {rig.fip.address} within 0.5 s" in failure(run)
    assert rig.log == []


def test_a_workflow_that_crashes_before_answering_is_left_to_its_app_prompt(tmp_path: Path):
    rig = Rig(tmp_path, fip={"serves": False, "crash_after": 0})

    run = rig.run({"acquire.fip.failed": "skip", START: True})

    assert run.status is RunStatus.COMPLETED
    assert run.output("acquire") == {"behavior": "VrForaging", "fip": None}
    assert rig.log == ["VrForaging Start"]


def test_a_workflow_that_crashes_while_another_starts_is_not_started(tmp_path: Path):
    rig = Rig(tmp_path, fip={"start_delay": 3}, vr={"crash_after": 1.5})

    run = rig.run({START: True, "acquire.behavior.failed": "skip"})

    assert run.status is RunStatus.COMPLETED
    assert run.output("acquire") == {"behavior": None, "fip": "Fip"}
    assert rig.log == ["Fip Start"]


@pytest.mark.parametrize("make", [bonsai_control.vr_foraging, bonsai_control.fip])
def test_start_waits_longer_than_the_workflow(make):
    workflow = make()
    assert workflow.start_timeout_s == {"VrForaging": 120, "Fip": 60}[workflow.name]
