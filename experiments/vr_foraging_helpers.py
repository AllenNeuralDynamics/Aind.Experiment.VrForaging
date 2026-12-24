"""VrForaging helpers: Smartsheet lookups, the manipulator position, the mappers and the QC report."""

import logging
from pathlib import Path
from typing import Any, cast

from aind_behavior_services.rig.aind_manipulator import ManipulatorPosition
from aind_behavior_services.session import Session
from aind_behavior_vr_foraging import data_contract
from aind_behavior_vr_foraging.rig import AindVrForagingRig
from aind_behavior_vr_foraging_data_mappers import DataMapperCli
from clabe import ui
from clabe.aind.smartsheet import SmartsheetScheduleClient
from clabe.apps import CurriculumOutcome
from clabe.launcher import Launcher
from clabe.logging import otel
from clabe.stores import Kind, Store
from contraqctor.contract.json import SoftwareEvents
from contraqctor.qc.results import RESULTS_FOLDER, render_report

logger = logging.getLogger(__name__)

#: A partial rig document: written under the "rig" name so it routes to, and layers onto, the rig in ficus.
_RIG_LAYER: Kind[dict[str, Any]] = Kind(dict, name="rig")


def add_scientific_contact_or_warn(smartsheet_client: SmartsheetScheduleClient, session: Session) -> Session:
    """Adds the scientific contact to the session, or warns and returns it unchanged (e.g. test runs)."""
    try:
        return smartsheet_client.add_scientific_contact(session)
    except ValueError as e:
        logger.warning("Could not add scientific contact from Smartsheet: %s", e)
        ui.notify(f"Continuing without a scientific contact: {e}", ui.MessageLevel.WARNING)
        return session


def disable_sniff_detector_without_thermistor(
    smartsheet_client: SmartsheetScheduleClient, session: Session, rig: AindVrForagingRig
) -> None:
    """Removes the harp sniff detector from the rig unless the smartsheet says the animal has a thermistor.

    The smartsheet stores ``has_thermistor`` as the string "true" or "false". A missing row,
    column or value is treated as no thermistor.
    """
    row = smartsheet_client.get_row(session.subject)
    value = getattr(row, "has_thermistor", None)
    if str(value).strip().lower() != "true":
        logger.info("Subject '%s' has no confirmed thermistor; disabling harp_sniff_detector.", session.subject)
        rig.harp_sniff_detector = None


def run_vr_foraging_mappers(
    launcher: Launcher,
    curriculum: CurriculumOutcome | None,
) -> None:
    """Maps the VrForaging data to the data schema (``acquisition.json``, ``instrument.json``, ...)."""
    assert launcher.repository.working_tree_dir is not None
    ui.notify("Running data mappers...", ui.MessageLevel.INFO)
    DataMapperCli(
        data_path=launcher.session_directory,
        repository_path=Path(launcher.repository.working_tree_dir) / "Aind.Behavior.VrForaging",
        curriculum_suggestion=curriculum.suggestion_path if curriculum else None,
        curriculum_repository_path=curriculum.settings.project_directory if curriculum else None,
    ).cli_cmd()


def run_data_qc(launcher: Launcher) -> Path | None:
    """Saves the VrForaging QC results, and an HTML report of them, with the session's logs.

    Returns the report, or None if the QC failed. The operator acknowledges a failure; it does not stop the session.
    """
    logs = launcher.session_directory / "behavior" / "Logs"
    results_path = logs / RESULTS_FOLDER
    report_path = logs / "qc_report.html"
    try:
        from aind_behavior_vr_foraging.data_qc import DataQcCli

        ui.notify("Running data QC...", ui.MessageLevel.INFO)
        DataQcCli(data_path=launcher.session_directory, output_path=results_path).cli_cmd()
        ui.notify(f"QC results saved to {results_path}", ui.MessageLevel.SUCCESS)
        render_report(results_path, report_path, title="VrForaging QC report")
    except Exception as e:  # noqa: BLE001 -- QC failures should be reported without aborting the session
        logger.error("Failed to run data QC: %s", e)
        otel.record_exception(e)
        ui.acknowledge(f"The session has no VrForaging QC: {e}", title="Data QC failed")
        return None
    return report_path


def show_qc_report(report_path: Path) -> None:
    """Shows the QC report until the operator is done with it.

    The report is self-contained (images inlined), so the run's page can show it in its frame; the terminal clients
    (TUI, console) open it in the OS browser instead, where it stays open after the run.
    """
    ui.html(report_path, title="VrForaging QC report", button_label="Done")


class ByAnimalManipulatorModifier:
    """Keeps the manipulator's initial position per animal, as a subject-scoped layer of the rig in ficus.

    Ficus merges the animal's layer into the rig it serves for that animal, so the rig the store resolves already
    starts the manipulator where the animal's last session left it: `inject` has nothing to add. `update` writes the
    position the session ended at back to that layer, for the animal's next session.
    """

    def __init__(self, subject: str, store: Store, *, launcher: Launcher) -> None:
        self._subject = subject
        self._store = store
        self._launcher = launcher

    def inject(self, rig: AindVrForagingRig) -> AindVrForagingRig:
        return rig

    def update(self) -> None:
        position = self._last_parking_position()
        partial_rig = {"manipulator": {"calibration": {"initial_position": position.model_dump(mode="json")}}}
        self._store.write(_RIG_LAYER, partial_rig, scope={"subject": self._subject})

    def _last_parking_position(self) -> ManipulatorPosition:
        _dataset = data_contract.dataset(self._launcher.session_directory)
        manipulator_parking_position: SoftwareEvents = cast(
            SoftwareEvents,
            _dataset["Behavior"]["SoftwareEvents"]["SpoutParkingPositions"].load(),
        )
        data: dict[str, Any] = manipulator_parking_position.data.iloc[-1]["data"]["ResetPosition"]
        return ManipulatorPosition.model_validate(data)
