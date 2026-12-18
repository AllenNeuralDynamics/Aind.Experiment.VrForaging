"""Open Ephys: its rig library, recording alongside the other apps, finding and mapping its sessions."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from aind_behavior_services.session import Session
from aind_physiology_openephys.app import AindBehaviorServicesOpenEphysApp
from aind_physiology_openephys.rig import AindPhysioOpenEphysRig
from aind_physiology_openephys_data_mappers import DataMapperCli as OpenEphysDataMapperCli
from clabe import ui
from clabe.remote import RemoteRepository, to_unc
from clabe.stores import Kind, LocalFileStore
from clabe.utils import is_this_computer

logger = logging.getLogger(__name__)

CONFIG_LIBRARY = Path(r"\\allen\aind\scratch\AindBehavior.db\AindPhysiologyOpenEphys")
# No validators: the default one overwrites ``rig_name`` and ``computer_name`` with this computer's, but an Open Ephys
# rig may name another computer (the one running Open Ephys) and has its own ``rig_name`` (its ``instrument_id``).
RIG = Kind.from_rig(AindPhysioOpenEphysRig, validators=None)
EXECUTABLE = Path(r"./Aind.Physiology.OpenEphys/.open-ephys/open-ephys.exe")


def resolve_rig() -> AindPhysioOpenEphysRig:
    """Prompts for / loads an Open Ephys rig from its configuration library."""
    return LocalFileStore(CONFIG_LIBRARY).resolve(RIG)


@asynccontextmanager
async def recording(
    open_ephys: AindBehaviorServicesOpenEphysApp, remote: RemoteRepository | None
) -> AsyncIterator[None]:
    """Records with Open Ephys, on ``remote`` or here, for as long as the block runs; stops also when it fails."""
    await open_ephys.launch(executor=remote)
    try:
        open_ephys.start()
        yield
    finally:
        try:
            open_ephys.stop()
        finally:
            await open_ephys.close()


def find_session_directory(session: Session) -> Path | None:
    """The Open Ephys session directory of ``session``, as this computer reaches it, or None if none was recorded.

    Looks in the data directory of each Open Ephys rig configured for this computer, through its administrative share
    when the rig is another computer. When more than one rig has a folder for the session, asks which one to use.
    """
    found = _recorded_session_directories(session)
    if len(found) <= 1:
        return found[0] if found else None
    picked = ui.pick(
        f"Found {len(found)} Open Ephys folders for {session.session_name}. Which one recorded this session?",
        [str(path) for path in found],
        none_label="None of them",
    )
    return Path(picked) if picked is not None else None


def _recorded_session_directories(session: Session) -> list[Path]:
    """Every existing Open Ephys folder for ``session``, one per distinct path, in rig order."""
    found: list[Path] = []
    for rig in LocalFileStore(CONFIG_LIBRARY).list(RIG):
        path = AindBehaviorServicesOpenEphysApp(rig, session, skip_validation=True).gui_session_directory
        if not is_this_computer(rig.computer_name):
            path = to_unc(path, host=rig.computer_name)
        if Path(path).is_dir() and Path(path) not in found:
            found.append(Path(path))
    return found


def run_mapper(session_directory: Path | None) -> None:
    """Maps the Open Ephys data in ``session_directory``; does nothing without one."""
    if session_directory is None:
        logger.info("No Open Ephys session directory; skipping Open Ephys mapper.")
        return
    OpenEphysDataMapperCli(data_path=session_directory).cli_cmd()
