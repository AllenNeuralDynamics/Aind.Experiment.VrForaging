"""Olfactometer calibration, and its recovery after a launcher crash."""

import datetime
import logging
from pathlib import Path

from aind_behavior_device_olfactometer.data_mappers import map_dataset
from aind_behavior_device_olfactometer.rig import OlfactometerCalibrationRig
from aind_behavior_device_olfactometer.task_logic import (
    OlfactometerCalibrationLogic,
    OlfactometerCalibrationParameters,
)
from aind_behavior_services.session import Session
from aind_behavior_services.utils import utcnow
from clabe import checks, steps, ui
from clabe.aind.watchdog import UploadGroup, WatchdogDataTransferService, WatchdogSettings
from clabe.apps import AindBehaviorServicesBonsaiApp, CommandResult
from clabe.launcher import Launcher
from clabe.logging import otel
from clabe.session import SessionBuilder
from clabe.stores import Kind
from clabe.workflow import Abort, Workflow
from contraqctor.qc.results import RESULTS_FOLDER, render_report
from pydantic import create_model

from .common import EXIT_PROMPT_TIMEOUT_S, ask_session_end_time, copy_logs, ficus_store

logger = logging.getLogger(__name__)

#: AIND marks calibration data assets with this subject id.
#: https://docs.allenneuraldynamics.org/en/latest/acquire_upload/calibration.html
_CALIBRATION_SUBJECT_ID = "calibration"

_REPOSITORY = Path("Aind.Behavior.Device.Olfactometer")
_NAMESPACE = "aind-behavior-device-olfactometer"
_RIG = Kind.from_rig(OlfactometerCalibrationRig)
_PARAMETER_FIELDS = ("full_flow_rate", "n_repeats_per_stimulus", "time_on", "time_off")
_ParametersForm = create_model(
    "OlfactometerCalibrationForm",
    **{
        name: (
            OlfactometerCalibrationParameters.model_fields[name].annotation,
            OlfactometerCalibrationParameters.model_fields[name],
        )
        for name in _PARAMETER_FIELDS
    },
)

calibrate_olfactometer = Workflow(
    "calibrate-olfactometer",
    description="Launches the olfactometer calibration",
    order=3,
    exit_prompt_timeout=EXIT_PROMPT_TIMEOUT_S,
)


@calibrate_olfactometer.step
def session(launcher: Launcher) -> Session:
    """Who calibrates; the subject is AIND's calibration subject, which the data mapper writes to the metadata."""
    return Session(
        subject=_CALIBRATION_SUBJECT_ID,
        experiment=OlfactometerCalibrationLogic.model_fields["name"].default,
        date=utcnow(),
        experimenter=SessionBuilder(launcher).prompt_experimenter(),
    )


@calibrate_olfactometer.step(title="Olfactometer rig")
def rig() -> OlfactometerCalibrationRig:
    return ficus_store(_NAMESPACE).resolve(_RIG)


calibrate_olfactometer.step(steps.preflight(checks.free_space(2e10)))


@calibrate_olfactometer.step(title="Calibration parameters")
def task() -> OlfactometerCalibrationLogic:
    form = ui.form(_ParametersForm)
    if form is None:
        raise Abort("Calibration cancelled.")
    return OlfactometerCalibrationLogic(
        task_parameters=OlfactometerCalibrationParameters.model_validate(form.model_dump())
    )


calibrate_olfactometer.step(steps.register())


# Irreversible: once the calibration is recorded, going back must not record it again. A failed one can be retried.
@calibrate_olfactometer.step(irreversible=True, cancellable=True)
async def calibrate(
    launcher: Launcher, session: Session, rig: OlfactometerCalibrationRig, task: OlfactometerCalibrationLogic
) -> CommandResult:
    return await AindBehaviorServicesBonsaiApp(
        workflow=_REPOSITORY / "src/main.bonsai",
        executable=_REPOSITORY / ".bonsai/Bonsai.exe",
        temp_directory=launcher.temp_dir,
        rig=rig,
        session=session,
        task=task,
    ).run_async()


# Also irreversible: going back to it would take the end time again, later than the calibration ended.
@calibrate_olfactometer.step(irreversible=True)
def session_end_time() -> datetime.datetime:
    """The calibration workflow logs no wall-clock end time, so the mapper needs this one."""
    return utcnow()


@calibrate_olfactometer.step
def mappers(launcher: Launcher, session_end_time: datetime.datetime) -> None:
    """Maps the calibration session to aind-data-schema metadata."""
    assert launcher.repository.working_tree_dir is not None
    ui.notify("Running data mappers...", ui.MessageLevel.INFO)
    map_dataset(
        launcher.session_directory,
        Path(launcher.repository.working_tree_dir) / _REPOSITORY,
        session_end_time=session_end_time,
    ).write_standard_files(launcher.session_directory)


@calibrate_olfactometer.step(title="Data QC")
def qc(launcher: Launcher) -> Path | None:
    """Saves the QC results of the calibration, and an HTML report of them, with the session's logs.

    Returns the report, or None if the QC failed.
    """
    logs = launcher.session_directory / "behavior" / "Logs"
    report_path = logs / "qc_report.html"
    try:
        from aind_behavior_device_olfactometer.data_qc import DataQcCli

        ui.notify("Running data QC...", ui.MessageLevel.INFO)
        DataQcCli(data_path=launcher.session_directory, output_path=logs / RESULTS_FOLDER).cli_cmd()
        ui.notify(f"QC results saved to {logs / RESULTS_FOLDER}", ui.MessageLevel.SUCCESS)
        render_report(logs / RESULTS_FOLDER, report_path, title="Olfactometer calibration QC report")
    except Exception as e:  # noqa: BLE001 -- QC failures should be reported without aborting the session
        logger.error("Failed to run data QC: %s", e)
        otel.record_exception(e)
        ui.acknowledge(f"The calibration has no QC: {e}", title="Data QC failed")
        return None
    return report_path


@calibrate_olfactometer.step(
    title="QC report",
    when=lambda qc: qc is not None,
    optional="Would you like to see the qc report?",
    optional_default=False,
)
def qc_report(qc: Path | None) -> None:
    assert qc is not None
    ui.html(qc, title="Olfactometer calibration QC report", button_label="Done")


calibrate_olfactometer.step(copy_logs)


@calibrate_olfactometer.step(optional="Would you like to transfer data?")
def transfer(launcher: Launcher, session: Session) -> None:
    """Hands the session to the watchdog, uploaded at once (a calibration session is small)."""
    # Its own upload group: clabe.yml's settings are VrForaging's.
    group = UploadGroup(
        name="calibration",
        job_type="upload_only_v2",
        creates_record=True,
        schedule_time=None,
        delete_modalities_source_after_success=True,
    )
    settings = WatchdogSettings(upload_groups=[group])
    settings.destination = Path(settings.destination) / session.subject
    WatchdogDataTransferService(source=launcher.session_directory, settings=settings, session=session).transfer()


# Recovery: map and transfer a calibration whose Bonsai workflow already completed ----------------------------------

recover_olfactometer_calibration = Workflow(
    "recover-olfactometer-calibration",
    description="Recovers an olfactometer calibration that already ran: maps and transfers its data",
    order=5,
    exit_prompt_timeout=EXIT_PROMPT_TIMEOUT_S,
)


@recover_olfactometer_calibration.step
def session_directory() -> Path:
    path = ui.path("Choose the calibration session directory to recover:", kind="dir", field="session_directory")
    if path is None:
        raise Abort("Session recovery cancelled.")
    return path


@recover_olfactometer_calibration.step(name="session")
def recorded_session(session_directory: Path) -> Session:
    return Session.model_validate_json((session_directory / "Behavior/Logs/session_input.json").read_text("utf-8"))


@recover_olfactometer_calibration.step(name="rig", title="Olfactometer rig")
def recorded_rig(session_directory: Path) -> OlfactometerCalibrationRig:
    path = session_directory / "Behavior/Logs/rig_input.json"
    return OlfactometerCalibrationRig.model_validate_json(path.read_text("utf-8"))


recover_olfactometer_calibration.step(steps.register())
recover_olfactometer_calibration.step(ask_session_end_time, name="session_end_time")
recover_olfactometer_calibration.step(mappers)
recover_olfactometer_calibration.step(qc)
recover_olfactometer_calibration.step(calibrate_olfactometer.get("qc_report"))
recover_olfactometer_calibration.step(copy_logs)
recover_olfactometer_calibration.step(transfer, optional="Would you like to transfer data?")
