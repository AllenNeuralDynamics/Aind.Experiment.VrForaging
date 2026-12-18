"""The FIP-only workflows (acquisition and photobleaching), and FIP's mapper and QC helpers."""

from functools import partial
from pathlib import Path
from typing import Any

import pytest
from aind_behavior_services.session import Session
from aind_physiology_fip.data_qc import DataQcCli
from aind_physiology_fip.protocol import FipProtocol
from clabe.apps import CommandError
from clabe.workflow import RunStatus
from contraqctor.qc.results import write_results

from experiments import bonsai_control, fip

from ._fake_bonsai import FakeBonsai, RequestLog
from ._workflow_runner import FakeLauncher, execute, started_steps

TRANSFER = "Would you like to transfer data?"
START_WORKFLOWS = bonsai_control.START_PROMPT_FIELD


class FakeApp:
    def __init__(self, log: list[str], name: str) -> None:
        self.log, self.name = log, name

    async def run_async(self) -> str:
        self.log.append(f"{self.name} runs")
        return self.name


@pytest.fixture
def launcher(tmp_path: Path) -> FakeLauncher:
    return FakeLauncher(session_directory=tmp_path / "session", temp_dir=tmp_path / "temp")


def test_fip_session_acquires_then_maps_qcs_and_copies_logs(monkeypatch, launcher: FakeLauncher):
    log: list[str] = []
    session = Session(subject="test-mouse")
    monkeypatch.setattr(fip, "fip_app", lambda launcher, rig, session: FakeApp(log, "fip"))
    monkeypatch.setattr(fip, "run_mapper", lambda launcher: log.append("mapper"))
    monkeypatch.setattr(fip, "run_data_qc", lambda launcher: log.append("qc"))
    monkeypatch.setattr(fip, "run_data_transfer", lambda launcher, session: log.append(f"transfer {session.subject}"))
    workflow = (
        fip.fip.variant("test-fip")
        .replace("session", lambda: session)
        .replace("rig", lambda: "fip-rig")
        .replace("preflight", lambda: None)
        .replace("register", lambda: None)
    )

    run, client = execute(workflow, {TRANSFER: True}, launcher=launcher)

    assert run.status is RunStatus.COMPLETED
    assert client.asked == [TRANSFER]
    assert log == ["fip runs", "mapper", "qc", "transfer test-mouse"]
    assert started_steps(run).index("copy_logs") < started_steps(run).index("transfer")


def test_fip_session_starts_fip_when_the_operator_agrees(monkeypatch, launcher: FakeLauncher):
    requests = RequestLog()
    served = requests.entries
    app = FakeBonsai("Fip", FipProtocol, requests)
    monkeypatch.setattr(fip, "fip_app", lambda launcher, rig, session: app)
    monkeypatch.setattr(bonsai_control, "fip", partial(bonsai_control.fip, address=app.address))
    workflow = (
        fip.fip.variant("test-fip")
        .replace("session", lambda: Session(subject="test-mouse"))
        .replace("rig", lambda: "fip-rig")
        .replace("preflight", lambda: None)
        .replace("register", lambda: None)
        .replace("mapper", lambda: None)
        .replace("qc", lambda: None)
    )

    run, client = execute(workflow, {START_WORKFLOWS: True, TRANSFER: False}, launcher=launcher)

    assert run.status is RunStatus.COMPLETED
    assert len(client.asked) == 2 and client.asked[1] == TRANSFER
    assert served == ["Fip Start"]
    assert run.output("acquire") == "Fip"
    assert (launcher.session_directory / "logs" / "sprig" / "Fip" / "rpc.jsonl").exists()


def test_photobleaching_runs_the_photobleaching_workflow_with_the_rig_only(monkeypatch, launcher: FakeLauncher):
    started: list[dict[str, Any]] = []

    class FakeBonsaiApp:
        def __init__(self, **kwargs: Any) -> None:
            started.append(kwargs)

        async def run_async(self) -> str:
            return "done"

    monkeypatch.setattr(fip, "AindBehaviorServicesBonsaiApp", FakeBonsaiApp)
    workflow = fip.fip_photobleaching.variant("test-photobleaching").replace("rig", lambda: "fip-rig")

    run, client = execute(workflow, launcher=launcher)

    assert run.status is RunStatus.COMPLETED and client.asked == []
    assert started == [
        {
            "workflow": Path("./Aind.Physiology.Fip/src/photobleaching.bonsai"),
            "executable": Path("./Aind.Physiology.Fip/.bonsai/bonsai.exe"),
            "temp_directory": launcher.temp_dir,
            "rig": "fip-rig",
            "is_editor_mode": False,
        }
    ]
    # Exits on success without waiting for Enter (clabe still waits after a failure).
    assert fip.fip_photobleaching.exit_prompt_timeout == 0


def test_photobleaching_ignores_a_failing_bonsai_exit(monkeypatch, launcher: FakeLauncher):
    """Bonsai can exit non-zero while tearing down after the scheduled stop (#57); the run still completes."""

    class FailingBonsaiApp:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def run_async(self) -> str:
            raise CommandError(exit_code=1, stderr="teardown exploded")

    monkeypatch.setattr(fip, "AindBehaviorServicesBonsaiApp", FailingBonsaiApp)
    workflow = fip.fip_photobleaching.variant("test-photobleaching").replace("rig", lambda: "fip-rig")

    run, client = execute(workflow, launcher=launcher)

    assert run.status is RunStatus.COMPLETED and client.asked == []


# Mapper and QC ----------------------------------------------------------------------------------------------------


def test_mapper_does_nothing_without_fip_data(monkeypatch, launcher: FakeLauncher):
    monkeypatch.setattr(fip, "FipDataMapperCli", lambda **kwargs: pytest.fail("the mapper must not run"))
    fip.run_mapper(launcher)


def record_qc(monkeypatch, *, fail_on: str | None = None) -> list[tuple[Path, Path | None]]:
    """Records what the QC of each epoch is given. The real ``DataQcCli`` is built, so its fields are checked."""
    calls: list[tuple[Path, Path | None]] = []

    def cli_cmd(self: DataQcCli) -> None:
        if self.data_path.name == fail_on:
            raise RuntimeError("bad epoch")
        calls.append((self.data_path, self.output_path))
        assert self.output_path is not None
        write_results([], self.output_path)

    monkeypatch.setattr(DataQcCli, "cli_cmd", cli_cmd)
    return calls


def test_qc_saves_one_results_folder_per_epoch_in_order(monkeypatch, launcher: FakeLauncher):
    fib = launcher.session_directory / "fib"
    for epoch in ("fip_2", "fip_1", "not_an_epoch"):
        (fib / epoch).mkdir(parents=True)
    calls = record_qc(monkeypatch)

    reports = fip.run_data_qc(launcher)

    results = fib / "contraqctor_qc"
    assert reports == [results / "fip_1" / "qc_report.html", results / "fip_2" / "qc_report.html"]
    assert all(report.is_file() for report in reports)
    assert calls == [(fib / "fip_1", results / "fip_1"), (fib / "fip_2", results / "fip_2")]


def test_a_qc_failure_is_reported_and_the_other_epochs_still_run(monkeypatch, launcher: FakeLauncher):
    for epoch in ("fip_1", "fip_2"):
        (launcher.session_directory / "fib" / epoch).mkdir(parents=True)
    calls = record_qc(monkeypatch, fail_on="fip_1")
    acknowledged: list[str] = []
    monkeypatch.setattr(fip.ui, "acknowledge", lambda message, **kwargs: acknowledged.append(message))

    fip.run_data_qc(launcher)  # must not raise: QC never aborts a session

    assert [data_path.name for data_path, _ in calls] == ["fip_2"]
    assert acknowledged == ["The session has no FIP QC for fip_1: bad epoch"]
