"""FIP: its rig library, app, mapper and QC, and the FIP-only workflows (acquisition and photobleaching)."""

import logging
from pathlib import Path

from aind_behavior_services.session import Session
from aind_physiology_fip.rig import AindPhysioFipRig
from aind_physiology_fip_data_mappers import DataMapperCli as FipDataMapperCli
from clabe import checks, steps, ui
from clabe.apps import AindBehaviorServicesBonsaiApp, CommandError, CommandResult
from clabe.launcher import Launcher
from clabe.logging import otel
from clabe.stores import Kind
from clabe.workflow import Workflow
from contraqctor.qc.results import RESULTS_FOLDER, render_report

from . import bonsai_control
from .common import EXIT_PROMPT_TIMEOUT_S, copy_logs, ficus_store, qc_report, run_data_transfer

logger = logging.getLogger(__name__)

_NAMESPACE = "aind-physiology-fip"
_RIG = Kind.from_rig(AindPhysioFipRig)
_WORKFLOW = Path(r"./Aind.Physiology.Fip/src/main.bonsai")
_PHOTOBLEACHING_WORKFLOW = Path(r"./Aind.Physiology.Fip/src/photobleaching.bonsai")
_BONSAI_EXECUTABLE = Path(r"./Aind.Physiology.Fip/.bonsai/bonsai.exe")


def resolve_rig() -> AindPhysioFipRig:
    """The FIP rig ficus serves for this computer."""
    return ficus_store(_NAMESPACE).resolve(_RIG)


def fip_app(launcher: Launcher, rig: AindPhysioFipRig, session: Session) -> AindBehaviorServicesBonsaiApp:
    """The FIP acquisition Bonsai workflow."""
    return AindBehaviorServicesBonsaiApp(
        workflow=_WORKFLOW,
        executable=_BONSAI_EXECUTABLE,
        temp_directory=launcher.temp_dir,
        rig=rig,
        session=session,
        is_editor_mode=False,
    )


def run_mapper(launcher: Launcher) -> None:
    """Runs the FIP instrument and acquisition mappers (``instrument_fib.json`` / ``acquisition_fib.json``)."""
    if not (launcher.session_directory / "fib").exists():
        logger.info("No 'fib' folder found under %s; skipping FIP mapper.", launcher.session_directory)
        return
    assert launcher.repository.working_tree_dir is not None
    ui.notify("Running FIP data mappers...", ui.MessageLevel.INFO)
    FipDataMapperCli(
        data_path=launcher.session_directory,
        repository_path=Path(launcher.repository.working_tree_dir) / "Aind.Physiology.Fip",
    ).cli_cmd()


def run_data_qc(launcher: Launcher) -> list[Path]:
    """Saves the QC results, and an HTML report of them, of each FIP recording of the session, if any.

    Returns the reports of the recordings whose QC ran. The operator acknowledges a failure; it does not stop the session.
    """
    fib_dir = launcher.session_directory / "fib"
    reports: list[Path] = []
    for epoch in sorted(fib_dir.glob("fip_*")):
        # One results folder per epoch: writing results replaces what the folder held.
        results_path = fib_dir / RESULTS_FOLDER / epoch.name
        try:
            from aind_physiology_fip.data_qc import DataQcCli

            ui.notify(f"Running FIP data QC on {epoch.name}...", ui.MessageLevel.INFO)
            DataQcCli(data_path=epoch, output_path=results_path).cli_cmd()
            ui.notify(f"FIP QC results saved to {results_path}", ui.MessageLevel.SUCCESS)
            title = f"FIP QC report ({epoch.name})"
            reports.append(render_report(results_path, results_path / "qc_report.html", title=title))
        except Exception as e:  # noqa: BLE001 -- QC failures should be reported without aborting the session
            logger.error("Failed to run FIP data QC on %s: %s", epoch.name, e)
            otel.record_exception(e)
            ui.acknowledge(f"The session has no FIP QC for {epoch.name}: {e}", title="FIP data QC failed")
    return reports


# FIP acquisition without the VrForaging behavior -------------------------------------------------------------------

fip = Workflow(
    "fip",
    description="Launches fiber photometry alone",
    order=5,
    exit_prompt_timeout=EXIT_PROMPT_TIMEOUT_S,
)

fip.step(steps.session())
fip.step(resolve_rig, name="rig", title="FIP rig")
fip.step(steps.preflight(checks.free_space(2e11)))
fip.step(steps.register())


# Irreversible: once the session is recorded, going back must not record it again. A failed one can be retried.
@fip.step(irreversible=True, cancellable=True)
async def acquire(launcher: Launcher, session: Session, rig: AindPhysioFipRig) -> CommandResult | None:
    """Runs FIP and starts it when the operator agrees. None: the operator continued without it after it failed."""
    apps = await bonsai_control.run(
        {"fip": fip_app(launcher, rig, session)}, [bonsai_control.fip()], launcher.session_directory
    )
    return apps["fip"]


@fip.step(title="FIP mapper")
def mapper(launcher: Launcher) -> None:
    run_mapper(launcher)


@fip.step(title="FIP QC")
def qc(launcher: Launcher) -> list[Path]:
    return run_data_qc(launcher)


fip.step(qc_report)


fip.step(copy_logs)


@fip.step(optional="Would you like to transfer data?")
def transfer(launcher: Launcher, session: Session) -> None:
    run_data_transfer(launcher, session)


# Photobleaching: the workflow only takes the rig (no session, data, mappers, QC or transfer). It exits without
# waiting for the user to close the session. Nothing is recorded, so a non-zero Bonsai exit is logged and ignored:
# tearing the workflow down after its scheduled stop can fail (#57), and that would otherwise hold the launcher open.

fip_photobleaching = Workflow(
    "fip-photobleaching",
    description="Launches fiber photometry photobleaching. Nothing is recorded",
    order=6,
    exit_prompt_timeout=0,
)

fip_photobleaching.step(resolve_rig, name="rig", title="FIP rig")


@fip_photobleaching.step
async def photobleach(launcher: Launcher, rig: AindPhysioFipRig) -> CommandResult | None:
    try:
        return await AindBehaviorServicesBonsaiApp(
            workflow=_PHOTOBLEACHING_WORKFLOW,
            executable=_BONSAI_EXECUTABLE,
            temp_directory=launcher.temp_dir,
            rig=rig,
            is_editor_mode=False,
        ).run_async()
    except CommandError as e:
        logger.warning("Photobleaching workflow exited with code %s; ignoring it. stderr: %s", e.exit_code, e.stderr)
        otel.record_exception(e)
        return None
