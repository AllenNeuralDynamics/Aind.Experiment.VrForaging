"""The workflows ``main.py`` registers, and the VrForaging QC that is saved with every session."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from aind_behavior_vr_foraging.data_qc import DataQcCli
from clabe.workflow import Workflow
from contraqctor.qc.results import write_results

import main
from experiments import vr_foraging_helpers

WORKFLOWS: list[Workflow] = [getattr(main, name) for name in main.__all__]


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda workflow: workflow.name)
def test_every_workflow_has_a_description(workflow: Workflow):
    # The daemon's page shows it under the workflow's name.
    assert workflow.description


def test_descriptions_are_distinct():
    # A variant copies its workflow's description unless it is given its own.
    descriptions = [workflow.description for workflow in WORKFLOWS]
    assert len(set(descriptions)) == len(descriptions)


@pytest.mark.parametrize(
    ("workflow", "irreversible"),
    [
        # acquire becomes irreversible partway through, once its apps start (``irreversible()``), not on entry.
        (main.vr_foraging, ["register"]),
        (main.vr_foraging_fip, ["register"]),
        (main.fip, ["register", "acquire"]),
        (main.calibrate_olfactometer, ["register", "calibrate", "session_end_time"]),
    ],
    ids=lambda value: value.name if isinstance(value, Workflow) else None,
)
def test_what_records_data_is_irreversible(workflow: Workflow, irreversible: list[str]):
    # Once it has recorded, going back must not record (nor take the end time) again; see the workflow tests.
    assert [step.name for step in workflow.steps if step.irreversible] == irreversible


def fake_qc(monkeypatch: pytest.MonkeyPatch, *, fails: bool = False) -> None:
    """Replaces the QC itself by an empty one. The real ``DataQcCli`` is built, so its fields are checked."""

    def cli_cmd(self: DataQcCli) -> None:
        if fails:
            raise RuntimeError("bad dataset")
        assert self.output_path is not None
        write_results([], self.output_path)

    monkeypatch.setattr(DataQcCli, "cli_cmd", cli_cmd)
    monkeypatch.setattr(vr_foraging_helpers.ui, "notify", lambda *args, **kwargs: None)


def test_qc_saves_its_results_and_report_with_the_session_logs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    fake_qc(monkeypatch)

    report = vr_foraging_helpers.run_data_qc(SimpleNamespace(session_directory=tmp_path))  # type: ignore[arg-type]

    logs = tmp_path / "behavior" / "Logs"
    assert report == [logs / "qc_report.html"] and report[0].is_file()
    assert (logs / "contraqctor_qc" / "results.json").is_file()


def test_a_failed_qc_is_acknowledged_not_raised(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    fake_qc(monkeypatch, fails=True)
    acknowledged: list[str] = []
    monkeypatch.setattr(vr_foraging_helpers.ui, "acknowledge", lambda message, **kwargs: acknowledged.append(message))

    assert vr_foraging_helpers.run_data_qc(SimpleNamespace(session_directory=tmp_path)) == []  # type: ignore[arg-type]
    assert acknowledged == ["The session has no VrForaging QC: bad dataset"]
