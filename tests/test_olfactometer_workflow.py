"""The QC saved with every olfactometer calibration."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from aind_behavior_device_olfactometer.data_qc import DataQcCli
from contraqctor.qc.results import write_results

from experiments import olfactometer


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
    assert report == ([] if fails else [logs / "qc_report.html"])
    assert (logs / "contraqctor_qc" / "results.json").is_file() is not fails
    assert (logs / "qc_report.html").is_file() is not fails
    assert ["bad calibration" in message for message in acknowledged] == ([True] if fails else [])
