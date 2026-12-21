import asyncio
from typing import Any

import pytest
from clabe.workflow import concurrently

from experiments import open_ephys


class FakeOpenEphys:
    def __init__(self, events: list[str], *, fail_launch: bool = False) -> None:
        self.events = events
        self.fail_launch = fail_launch

    async def launch(self, executor: Any = None) -> None:
        self.events.append(f"launch on {executor}")
        if self.fail_launch:
            raise RuntimeError("no GUI")

    def start(self) -> None:
        self.events.append("start")

    def stop(self) -> None:
        self.events.append("stop")

    async def close(self) -> None:
        self.events.append("close")


class FakeApp:
    def __init__(self, name: str, events: list[str], *, steps: int = 1, fail: bool = False) -> None:
        self.name, self.events, self.steps, self.fail = name, events, steps, fail

    async def run_async(self) -> str:
        self.events.append(f"{self.name} start")
        for _ in range(self.steps):
            await asyncio.sleep(0)
        self.events.append(f"{self.name} end")
        if self.fail:
            raise RuntimeError(f"{self.name} failed")
        return self.name


def _record(events: list[str], apps: dict[str, FakeApp], **ephys: Any) -> dict[str, Any]:
    async def acquire() -> dict[str, Any]:
        async with open_ephys.recording(FakeOpenEphys(events, **ephys), "rig-b"):  # type: ignore[arg-type]
            return await concurrently(**{name: app.run_async for name, app in apps.items()})

    return asyncio.run(acquire())


def test_records_from_before_the_apps_start_until_they_all_end():
    events: list[str] = []
    result = _record(events, {"behavior": FakeApp("behavior", events), "fip": FakeApp("fip", events, steps=3)})
    assert events[:2] == ["launch on rig-b", "start"]
    assert events[-3:] == ["fip end", "stop", "close"]
    assert result == {"behavior": "behavior", "fip": "fip"}


def test_stops_recording_when_an_app_fails():
    events: list[str] = []
    with pytest.raises(BaseException):  # noqa: B017 -- outside a run, clabe stops every branch and raises
        _record(events, {"behavior": FakeApp("behavior", events, fail=True)})
    assert events[-2:] == ["stop", "close"]


def test_apps_do_not_start_when_open_ephys_fails_to_start():
    events: list[str] = []
    with pytest.raises(BaseException):  # noqa: B017
        _record(events, {"behavior": FakeApp("behavior", events)}, fail_launch=True)
    assert events == ["launch on rig-b"]


class _Session:
    session_name = "test-mouse_2026-11-25"


@pytest.mark.parametrize(
    ("found", "expected"),
    [([], None), (["a"], "a")],
)
def test_find_session_directory_does_not_ask_with_at_most_one_folder(monkeypatch, tmp_path, found, expected):
    paths = [tmp_path / name for name in found]
    monkeypatch.setattr(open_ephys, "_recorded_session_directories", lambda session: paths)
    monkeypatch.setattr(open_ephys.ui, "pick", lambda *a, **k: pytest.fail("should not ask"))

    result = open_ephys.find_session_directory(_Session())

    assert result == (tmp_path / expected if expected else None)


@pytest.mark.parametrize("picked", ["b", None])
def test_find_session_directory_asks_which_folder_when_several_match(monkeypatch, tmp_path, picked):
    paths = [tmp_path / "a", tmp_path / "b"]
    asked: dict[str, Any] = {}

    def pick(label, options, **kwargs):
        asked["options"] = options
        return str(tmp_path / picked) if picked else None

    monkeypatch.setattr(open_ephys, "_recorded_session_directories", lambda session: paths)
    monkeypatch.setattr(open_ephys.ui, "pick", pick)

    result = open_ephys.find_session_directory(_Session())

    assert asked["options"] == [str(p) for p in paths]
    assert result == (tmp_path / picked if picked else None)


def test_recorded_session_directories_lists_a_shared_folder_once(monkeypatch, tmp_path):
    folder = tmp_path / "data" / "test-mouse"
    folder.mkdir(parents=True)

    class Rig:
        computer_name = "this-computer"

    class App:
        def __init__(self, rig, session, skip_validation):
            self.gui_session_directory = folder

    class Library:
        def __init__(self, path):
            pass

        def list(self, kind):
            return [Rig(), Rig()]

    monkeypatch.setattr(open_ephys, "LocalFileStore", Library)
    monkeypatch.setattr(open_ephys, "AindBehaviorServicesOpenEphysApp", App)
    monkeypatch.setattr(open_ephys, "is_this_computer", lambda name: True)

    assert open_ephys._recorded_session_directories(_Session()) == [folder]
