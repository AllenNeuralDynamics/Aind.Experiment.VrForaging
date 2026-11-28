"""The VrForaging workflow, with FIP and Open Ephys recording alongside when the session calls for them.

One workflow covers every combination: the ``modalities`` step decides which physiology modalities record, and the
steps of each modality only run when it is on (``when=``). ``vr-foraging-fip`` and ``vr-foraging-ephys`` are the same
workflow with that step fixed.
"""

import contextlib
import datetime
from pathlib import Path
from typing import Any

from aind_behavior_curriculum import TrainerState
from aind_behavior_services.session import Session
from aind_behavior_services.utils import utcnow
from aind_behavior_vr_foraging.data_contract.utils import calculate_consumed_water
from aind_behavior_vr_foraging.rig import AindVrForagingRig
from aind_behavior_vr_foraging.task_logic import AindVrForagingTaskLogic
from aind_physiology_fip.rig import AindPhysioFipRig
from aind_physiology_openephys.app import AindBehaviorServicesOpenEphysApp
from aind_physiology_openephys.rig import AindPhysioOpenEphysRig
from clabe import checks, steps, ui
from clabe.aind.dataverse import DataverseStore
from clabe.aind.smartsheet import SmartsheetScheduleClient
from clabe.apps import AindBehaviorServicesBonsaiApp, CommandResult, CurriculumOutcome
from clabe.launcher import Launcher
from clabe.remote import RemoteRepository
from clabe.stores import CompositeStore, Kind, LocalFileStore, Store
from clabe.workflow import GoBack, OnFailure, Workflow, concurrently, irreversible
from pydantic import BaseModel

from . import fip, open_ephys
from .common import EXIT_PROMPT_TIMEOUT_S, copy_logs, get_session_duration, run_data_transfer
from .curriculum_helpers import prepare_past_metrics
from .vr_foraging_helpers import (
    ByAnimalManipulatorModifier,
    add_scientific_contact_or_warn,
    disable_sniff_detector_without_thermistor,
    run_data_qc,
    run_vr_foraging_mappers,
)

CONFIG_LIBRARY = Path(r"\\allen\aind\scratch\AindBehavior.db\AindVrForaging")
RIG = Kind.from_rig(AindVrForagingRig)
_TRAINER_STATE = Kind.from_trainer_state()
_TASK_NAME = AindVrForagingTaskLogic.model_fields["name"].default
assert isinstance(_TASK_NAME, str), "AindVrForagingTaskLogic must define a default task name."
_BONSAI_WORKFLOW = Path(r"./Aind.Behavior.VrForaging/src/main.bonsai")
_BONSAI_EXECUTABLE = Path(r"./Aind.Behavior.VrForaging/.bonsai/bonsai.exe")
# Shorter sessions are not submitted for upload, to keep sporadic sessions out of the data pipeline.
_MIN_SESSION_DURATION = datetime.timedelta(minutes=5)
# Shorter sessions ask before the curriculum runs: likely started by mistake, they must not move the animal on.
_MIN_CURRICULUM_SESSION_DURATION = datetime.timedelta(minutes=10)
SKIP_CURRICULUM, RUN_CURRICULUM = "skip", "run"


class Modalities(BaseModel, frozen=True):
    """The physiology modalities recording with the behavior."""

    has_fip: bool = False
    has_ephys: bool = False


def behavior_store(session: Session) -> Store:
    """The configuration store, scoped to the animal and the task."""
    return CompositeStore(
        default=LocalFileStore(CONFIG_LIBRARY),
        routes={_TRAINER_STATE.name: DataverseStore()},
    ).scoped(subject=session.subject, task_name=_TASK_NAME)


def behavior_app(
    launcher: Launcher, rig: AindVrForagingRig, session: Session, task: AindVrForagingTaskLogic
) -> AindBehaviorServicesBonsaiApp:
    """The VrForaging Bonsai workflow."""
    return AindBehaviorServicesBonsaiApp(
        workflow=_BONSAI_WORKFLOW,
        executable=_BONSAI_EXECUTABLE,
        temp_directory=launcher.temp_dir,
        rig=rig,
        session=session,
        task=task,
    )


vr_foraging = Workflow(
    "vr-foraging",
    description="Launches VrForaging behavior only",
    order=0,
    exit_prompt_timeout=EXIT_PROMPT_TIMEOUT_S,
)

# Session ----------------------------------------------------------------------------------------------------------

vr_foraging.step(steps.session(), name="subject", title="Animal")


@vr_foraging.step
def smartsheet() -> SmartsheetScheduleClient:
    return SmartsheetScheduleClient()


@vr_foraging.step
def session(subject: Session, smartsheet: SmartsheetScheduleClient) -> Session:
    """The session, with the animal's scientific contact when the Smartsheet has one."""
    return add_scientific_contact_or_warn(smartsheet, subject)


@vr_foraging.step
def modalities() -> Modalities:
    """VrForaging alone. The variants at the end of this module fix this step to add FIP or Open Ephys."""
    return Modalities()


# Rig and task configuration ---------------------------------------------------------------------------------------


@vr_foraging.step
def store(session: Session) -> Store:
    return behavior_store(session)


@vr_foraging.step
def trainer_state(store: Store) -> TrainerState:
    """The animal's current stage."""
    state = store.resolve(_TRAINER_STATE)
    assert state.stage is not None
    return state


@vr_foraging.step
def task(trainer_state: TrainerState) -> AindVrForagingTaskLogic:
    """The task logic of the animal's current stage."""
    assert trainer_state.stage is not None
    return AindVrForagingTaskLogic.model_validate_json(trainer_state.stage.task.model_dump_json())


@vr_foraging.step(title="VR Foraging rig")
def rig(store: Store, session: Session, smartsheet: SmartsheetScheduleClient) -> AindVrForagingRig:
    """The rig, without the sniff detector unless the animal has a thermistor."""
    vr_rig = store.resolve(RIG)
    disable_sniff_detector_without_thermistor(smartsheet, session, vr_rig)
    return vr_rig


vr_foraging.step(fip.resolve_rig, name="fip_rig", title="FIP rig", when=lambda modalities: modalities.has_fip)


vr_foraging.step(
    open_ephys.resolve_rig, name="open_ephys_rig", title="Open Ephys rig", when=lambda modalities: modalities.has_ephys
)


# Review and preflight checks --------------------------------------------------------------------------------------


@vr_foraging.step
def confirm_session(
    session: Session,
    trainer_state: TrainerState,
    modalities: Modalities,
    open_ephys_rig: AindPhysioOpenEphysRig | None,
) -> None:
    """Shows who runs which animal, stage and modalities; "Go back" asks for the animal again."""
    physiology = [name for name, on in (("FIP", modalities.has_fip), ("Open Ephys", modalities.has_ephys)) if on]
    summary = {
        "Mouse": session.subject,
        "Experimenter": ", ".join(session.experimenter) if session.experimenter else None,
        "Curriculum": trainer_state.curriculum.name if trainer_state.curriculum else None,
        "Stage": trainer_state.stage.name if trainer_state.stage else None,
        "Physiology": ", ".join(physiology) or None,
    }
    if open_ephys_rig is not None:
        summary["Open Ephys rig"] = f"{open_ephys_rig.rig_name} on {open_ephys_rig.computer_name}"
    confirmed = ui.table(
        ["Item", "Value"],
        [[key, value] for key, value in summary.items()],
        title="Confirm Session Information",
        prompt="Is this information correct?",
        confirm_label="Looks good",
        cancel_label="Go back",
    )
    if not confirmed:
        raise GoBack("subject")


# The Open Ephys computer's daemon: started if down, and its checkout checked against this one. None when it is this
# computer.
vr_foraging.step(
    steps.remote(lambda open_ephys_rig: open_ephys_rig.computer_name),
    title="Open Ephys computer",
    when=lambda modalities: modalities.has_ephys,
)


@vr_foraging.step(when=lambda modalities: modalities.has_ephys)
def open_ephys_app(
    session: Session, open_ephys_rig: AindPhysioOpenEphysRig, remote: RemoteRepository | None
) -> AindBehaviorServicesOpenEphysApp:
    """Open Ephys, on the computer its rig names. On another computer, its GUI and signal chain are not looked for
    here: `remote` checked that computer's checkout matches this one."""
    return AindBehaviorServicesOpenEphysApp(
        open_ephys_rig, session, executable=open_ephys.EXECUTABLE, skip_validation=remote is not None
    )


vr_foraging.step(steps.preflight(checks.free_space(2e11)))
vr_foraging.step(steps.register())


@vr_foraging.step(when=lambda modalities: modalities.has_ephys)
def open_ephys_session_directory(
    launcher: Launcher,
    session: Session,
    open_ephys_app: AindBehaviorServicesOpenEphysApp,
    remote: RemoteRepository | None,
) -> Path:
    """Where Open Ephys records the session, as this computer reaches it. The folder joins
    ``launcher.session_directories``, so the data transfer includes it: registered on the Open Ephys computer, or
    added on this one."""
    if remote is None:
        return launcher.add_session_directory(open_ephys_app.gui_session_directory)
    remote.register_session(session, open_ephys_app.rig.data_directory)
    return Path(remote.session_directory_unc)


@vr_foraging.step(title="Manipulator position")
def manipulator(launcher: Launcher, store: Store, session: Session) -> ByAnimalManipulatorModifier:
    """Where the animal's last session left the manipulator."""
    return ByAnimalManipulatorModifier(subject=session.subject, store=store, launcher=launcher)


@vr_foraging.step
def positioned_rig(rig: AindVrForagingRig, manipulator: ByAnimalManipulatorModifier) -> AindVrForagingRig:
    """The rig that runs, with the manipulator starting where the animal's last session left it."""
    return manipulator.inject(rig)


# Acquisition ------------------------------------------------------------------------------------------------------


# The point of no return is partway through: once the apps start, going back must not record the session again (into
# the same session folder). A failed acquisition can still be retried; it has not completed.
@vr_foraging.step(cancellable=True, on_failure=OnFailure.RETRY | OnFailure.ABORT)
async def acquire(
    launcher: Launcher,
    session: Session,
    positioned_rig: AindVrForagingRig,
    task: AindVrForagingTaskLogic,
    fip_rig: AindPhysioFipRig | None,
    open_ephys_app: AindBehaviorServicesOpenEphysApp | None,
    remote: RemoteRepository | None,
) -> dict[str, Any]:
    """Runs VrForaging, and FIP alongside when it records. Open Ephys, when it records, starts before them and stops
    once they end; if it fails to start, the step fails and nothing runs. On failure, Retry or Abort."""
    apps = {"behavior": behavior_app(launcher, positioned_rig, session, task)}
    if fip_rig is not None:
        apps["fip"] = fip.fip_app(launcher, fip_rig, session)
    irreversible()
    async with open_ephys.recording(open_ephys_app, remote) if open_ephys_app is not None else contextlib.nullcontext():
        return await concurrently(**{name: app.run_async for name, app in apps.items()})


# Also irreversible: going back to it would take the end time again, later than the session ended.
@vr_foraging.step(irreversible=True)
def session_end_time() -> datetime.datetime:
    return utcnow()


# After the session ------------------------------------------------------------------------------------------------


@vr_foraging.step(on_error="warn")
def save_manipulator_position(manipulator: ByAnimalManipulatorModifier) -> None:
    """Stores where the manipulator ended, for the animal's next session."""
    manipulator.update()


def write_past_metrics(session: Session, trainer_state: TrainerState, launcher: Launcher) -> None:
    """Writes the animal's recent sessions where history-dependent curricula read them. Never fails."""
    assert trainer_state.stage is not None
    prepare_past_metrics(
        launcher.session_directory,
        subject=session.subject,
        before=session.date,
        task_name=trainer_state.stage.task.name,
    )


def _minutes_and_seconds(duration: datetime.timedelta) -> str:
    minutes, seconds = divmod(round(duration.total_seconds()), 60)
    return f"{minutes} min {seconds} s"


@vr_foraging.step(title="Short session check")
def evaluate_curriculum(launcher: Launcher, session: Session) -> bool:
    """Whether the curriculum runs: always for a session of 10 min or more. A shorter one (or one whose duration
    cannot be read) was likely started by mistake, so the operator is asked, and skipping is the default."""
    duration = get_session_duration(launcher.session_directory, session.date)
    if duration is not None and duration >= _MIN_CURRICULUM_SESSION_DURATION:
        return True
    lasted = (
        "Could not determine how long this session lasted"
        if duration is None
        else f"This session lasted {_minutes_and_seconds(duration)}, less than "
        f"{_minutes_and_seconds(_MIN_CURRICULUM_SESSION_DURATION)}"
    )
    answer = ui.pick(
        f"{lasted}. Are you sure you want to run the curriculum? It may move the animal to its next stage.",
        [
            ui.Choice(SKIP_CURRICULUM, "Skip the curriculum"),
            ui.Choice(RUN_CURRICULUM, "Run the curriculum"),
        ],
        default=SKIP_CURRICULUM,
        allow_none=False,
        field="short_session",
    )
    return answer == RUN_CURRICULUM


def runs_curriculum(evaluate_curriculum: bool) -> bool:
    return evaluate_curriculum


# Skipped, the curriculum's outcome is None: the mappers then record no curriculum suggestion.
vr_foraging.step(steps.curriculum(before=write_past_metrics), when=runs_curriculum)


vr_foraging.step(steps.waterlog(lambda launcher: calculate_consumed_water(launcher.session_directory)))


@vr_foraging.step
def mappers(launcher: Launcher, curriculum: CurriculumOutcome | None, session_end_time: datetime.datetime) -> None:
    """Maps the VrForaging data to the data schema."""
    run_vr_foraging_mappers(launcher, curriculum, session_end_time)


@vr_foraging.step(title="FIP mapper", when=lambda modalities: modalities.has_fip)
def fip_mapper(launcher: Launcher) -> None:
    fip.run_mapper(launcher)


@vr_foraging.step(title="Open Ephys mapper", when=lambda modalities: modalities.has_ephys)
def open_ephys_mapper(open_ephys_session_directory: Path) -> None:
    open_ephys.run_mapper(open_ephys_session_directory)


@vr_foraging.step(title="Data QC", optional="Would you like to generate a qc report?", optional_default=False)
def qc(launcher: Launcher) -> None:
    """Generates the VrForaging QC report, and FIP's when the session has FIP data."""
    run_data_qc(launcher)
    fip.run_data_qc(launcher)


vr_foraging.step(copy_logs)


@vr_foraging.step(optional="Would you like to transfer data?")
def transfer(launcher: Launcher, session: Session, smartsheet: SmartsheetScheduleClient) -> None:
    """Hands the session to the watchdog: the folders of every computer it was recorded on."""
    run_data_transfer(launcher, session, smartsheet_client=smartsheet, min_session_duration=_MIN_SESSION_DURATION)


# Variants, until the modalities are decided per session -----------------------------------------------------------


def with_fip() -> Modalities:
    """VrForaging and FIP."""
    return Modalities(has_fip=True)


vr_foraging_fip = vr_foraging.variant(
    "vr-foraging-fip", description="Launches VrForaging behavior and fiber photometry in the same session", order=1
).replace("modalities", with_fip)


def with_open_ephys() -> Modalities:
    """VrForaging and Open Ephys, here or on the computer its rig names."""
    return Modalities(has_ephys=True)


vr_foraging_ephys = vr_foraging.variant(
    "vr-foraging-ephys", description="Launches VrForaging behavior and Open Ephys in the same session", order=7
).replace("modalities", with_open_ephys)


# Calibration: the rig alone, nothing recorded ---------------------------------------------------------------------

calibration = Workflow(
    "calibration",
    description='Opens VrForaging with "calibration" as a subject. Only use for calibration/tests',
    order=2,
    exit_prompt_timeout=EXIT_PROMPT_TIMEOUT_S,
)


@calibration.step(name="session")
def calibration_session() -> Session:
    return Session(
        subject="CALIBRATION",
        experiment="CALIBRATION",
        date=utcnow(),
        allow_dirty_repo=True,
        notes="Session for rig calibration. No actual experiment data will be recorded.",
    )


@calibration.step(name="rig", title="VR Foraging rig")
def calibration_rig() -> AindVrForagingRig:
    return LocalFileStore(CONFIG_LIBRARY).resolve(RIG)


calibration.step(steps.register())


@calibration.step(cancellable=True)
async def calibrate(launcher: Launcher, session: Session, rig: AindVrForagingRig) -> CommandResult:
    return await behavior_app(launcher, rig, session, AindVrForagingTaskLogic()).run_async()
