"""The experiments read and write their configuration in ficus: which namespace, rig and animal each call addresses.

A fake confierge client stands in for ficus and records every call, so these tests pin what is sent without a server.
"""

from typing import Any, ClassVar

import pytest
from aind_behavior_services.rig.aind_manipulator import ManipulatorPosition
from aind_behavior_services.session import Session
from clabe.aind import confierge
from clabe.stores import Kind, MemoryStore

from experiments import common, fip, olfactometer, vr_foraging
from experiments.vr_foraging_helpers import ByAnimalManipulatorModifier

_RIG_ID = "FRG.4-A"
_SUBJECT = "999999"
_RECORD = Kind(dict, name="some_record")


class FakeConfierge:
    """Records the reads and writes the store sends to ficus."""

    calls: ClassVar[list[tuple[str, dict[str, Any]]]] = []

    def __init__(self, base_url: str | None = None) -> None:
        self.base_url = base_url

    def get_config_safe(self, **kwargs: Any) -> dict[str, Any]:
        FakeConfierge.calls.append(("get", kwargs))
        return {"rig_name": _RIG_ID}

    def post_config_file(self, **kwargs: Any) -> None:
        FakeConfierge.calls.append(("post", kwargs))


@pytest.fixture(autouse=True)
def fake_ficus(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    FakeConfierge.calls = []
    monkeypatch.setattr(confierge, "Confierge", FakeConfierge)
    monkeypatch.setenv("aibs_comp_id", _RIG_ID)
    # The trainer state lives in Dataverse, whose store reads credentials from the network when built.
    monkeypatch.setattr(vr_foraging, "DataverseStore", MemoryStore)
    return FakeConfierge.calls


def test_ficus_store_is_scoped_to_the_aind_rig_id_not_the_computer_name(fake_ficus, monkeypatch):
    monkeypatch.setenv("COMPUTERNAME", "W10DT000000")
    common.ficus_store("some-namespace").resolve(_RECORD)
    assert fake_ficus == [("get", {"namespace": "some-namespace", "mode": None, "scopes": {"hostname": _RIG_ID}})]


def test_ficus_store_refuses_to_run_without_a_rig_id(monkeypatch):
    monkeypatch.delenv("aibs_comp_id")
    with pytest.raises(ValueError):
        common.ficus_store("some-namespace")


def test_the_behavior_store_reads_the_rig_layered_for_the_animal(fake_ficus):
    vr_foraging.behavior_store(Session(subject=_SUBJECT)).resolve(_RECORD)
    assert fake_ficus == [
        (
            "get",
            {
                "namespace": "aind-behavior-vr-foraging",
                "mode": None,
                "scopes": {"hostname": _RIG_ID, "subject_id": _SUBJECT},
            },
        )
    ]


def test_the_manipulator_position_is_written_to_the_animals_layer_of_the_rig(fake_ficus, monkeypatch):
    store = vr_foraging.behavior_store(Session(subject=_SUBJECT))
    manipulator = ByAnimalManipulatorModifier(subject=_SUBJECT, store=store, launcher=None)  # type: ignore[arg-type]
    position = ManipulatorPosition(x=1.0, y1=2.0, y2=3.0, z=4.0)
    monkeypatch.setattr(manipulator, "_last_parking_position", lambda: position)

    manipulator.update()

    [(call, sent)] = fake_ficus
    assert call == "post"
    assert sent["namespace"] == "aind-behavior-vr-foraging"
    assert sent["scopes"] == {"hostname": _RIG_ID, "subject_id": _SUBJECT}
    assert sent["config_data"] == {
        "manipulator": {"calibration": {"initial_position": position.model_dump(mode="json")}}
    }
    assert sent["overwrite_defaults"] is False


def test_the_manipulator_leaves_the_rig_as_ficus_layered_it():
    manipulator = ByAnimalManipulatorModifier(subject=_SUBJECT, store=None, launcher=None)  # type: ignore[arg-type]
    rig = object()
    assert manipulator.inject(rig) is rig  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("resolve", "module", "namespace"),
    [
        (fip.resolve_rig, fip, "aind-physiology-fip"),
        (olfactometer.rig, olfactometer, "aind-behavior-device-olfactometer"),
        (vr_foraging.calibration_rig, vr_foraging, "aind-behavior-vr-foraging"),
    ],
)
def test_each_rig_comes_from_its_namespace(monkeypatch, resolve, module, namespace):
    asked: list[str] = []

    class Store:
        def resolve(self, kind: Kind) -> str:
            return f"{kind.name} from {asked[-1]}"

    monkeypatch.setattr(module, "ficus_store", lambda ns: asked.append(ns) or Store())
    assert resolve() == f"rig from {namespace}"
