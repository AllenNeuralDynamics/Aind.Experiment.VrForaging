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
