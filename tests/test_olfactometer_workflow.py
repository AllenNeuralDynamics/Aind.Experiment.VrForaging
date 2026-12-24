"""The QC saved with every olfactometer calibration."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from aind_behavior_device_olfactometer.data_qc import DataQcCli
from clabe.workflow import RunStatus, Workflow
from contraqctor.qc.results import write_results

from experiments import olfactometer

from ._workflow_runner import FakeLauncher, execute


@pytest.mark.parametrize("fails", [False, True])
def test_calibration_qc_is_saved_or_its_failure_acknowledged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fails: bool
):
    def cli_cmd(self: DataQcCli) -> None:
        if fails:
            raise RuntimeError("bad calibration")
        assert self.output_path is not None
        write_results([], self.output_path)

    acknowledged: list[str] = []
    monkeypatch.setattr(DataQcCli, "cli_cmd", cli_cmd)
    monkeypatch.setattr(olfactometer.ui, "notify", lambda *args, **kwargs: None)
    monkeypatch.setattr(olfactometer.ui, "acknowledge", lambda message, **kwargs: acknowledged.append(message))

    report = olfactometer.qc(SimpleNamespace(session_directory=tmp_path))  # type: ignore[arg-type]

    logs = tmp_path / "behavior" / "Logs"
    assert report == (None if fails else logs / "qc_report.html")
    assert (logs / "contraqctor_qc" / "results.json").is_file() is not fails
    assert (logs / "qc_report.html").is_file() is not fails
    assert ["bad calibration" in message for message in acknowledged] == ([True] if fails else [])


QC = "Would you like to see the qc report?"


@pytest.mark.parametrize(
    "workflow", [olfactometer.calibrate_olfactometer, olfactometer.recover_olfactometer_calibration]
)
@pytest.mark.parametrize(
    ("report", "answers", "shown"), [("r.html", {QC: True}, 1), ("r.html", {QC: False}, 0), (None, {}, 0)]
)
def test_the_report_is_only_shown_when_there_is_one_and_it_is_asked_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, workflow: Workflow, report: str | None, answers: dict, shown: int
):
    pages: list[Path] = []
    monkeypatch.setattr(olfactometer.ui, "html", lambda source, **kwargs: pages.append(source))
    only_qc = Workflow("test-qc-report", description="The QC steps alone")
    only_qc.step(lambda: Path(report) if report else None, name="qc")
    only_qc.step(workflow.get("qc_report"))

    run, client = execute(only_qc, answers, launcher=FakeLauncher(tmp_path, tmp_path))

    assert run.status is RunStatus.COMPLETED
    assert client.asked == list(answers)
    assert len(pages) == shown
