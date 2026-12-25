import json
from pathlib import Path

import pytest
from box import Box

from phenix_apps.apps.scorch.app import parse_metadata, validate_metadata
from phenix_apps.apps.scorch.qos.qos import QoS, QoSMetadata
from phenix_apps.testing.readme import readme_components

README = Path(__file__).parents[1] / "README.md"


def test_readme_has_examples():
    assert len(readme_components(README, "qos")) == 2


@pytest.mark.parametrize(
    "cmp", readme_components(README, "qos"), ids=lambda c: c["name"]
)
def test_readme_examples_are_valid_and_clean(cmp):
    _, warnings = validate_metadata(QoSMetadata, cmp["metadata"], cmp["name"])
    assert warnings == []


def test_readme_troubleshooting_errors_match():
    md = {
        "vms": [
            {"hostname": "vm-a", "rate": "1 mbit", "loss": 1},
            {"hostname": "vm-b", "delay": "100x"},
        ]
    }
    with pytest.raises(ValueError, match="2 problem") as exc:
        parse_metadata(QoSMetadata, md, "qos")
    readme = README.read_text()
    assert "vms.N: Value error, rate cannot be combined with loss or delay" in readme
    assert "vms.0: Value error, rate cannot be combined with loss or delay" in str(
        exc.value
    )


@pytest.mark.parametrize(
    ("entry", "field", "value"),
    [
        ({"loss": 25}, "loss", 25.0),
        ({"delay": " 1S "}, "delay", "1s"),
        ({"delay": "1m30s"}, "delay", "1m30s"),
        ({"rate": "500 kbit"}, "rate", "500 kbit"),
        ({"rate": "500kbit"}, "rate", "500 kbit"),  # used to crash on split(" ")
        ({"rate": "1.5  MBIT"}, "rate", "1500 kbit"),  # minimega wants whole numbers
        ({"rate": "0.25 gbit"}, "rate", "250 mbit"),
        ({"rate": "2.0 mbit"}, "rate", "2 mbit"),
        ({"delay": ".5s"}, "delay", ".5s"),
        ({"delay": "1.s"}, "delay", "1.s"),
        ({"delay": 100}, "delay", "100ms"),
        ({"delay": " 1.5 "}, "delay", "1.5ms"),
        ({"delay": ".5"}, "delay", ".5ms"),
        ({"delay": "0"}, "delay", "0ms"),
        ({"delay": "1.5h2.m"}, "delay", "1.5h2.m"),
    ],
)
def test_values_are_normalised(entry, field, value):
    config = parse_metadata(QoSMetadata, {"vms": [{"hostname": "vm-a", **entry}]}, "q")
    assert getattr(config.vms[0], field) == value


def test_variable_loss_works_alone_and_wins_over_loss():
    md = {
        "vms": [
            {"hostname": "vm-a", "variable_loss": 10},  # used to need a dummy loss
            {"hostname": "vm-b", "loss": 50, "variable_loss": 5},
        ]
    }
    config = parse_metadata(QoSMetadata, md, "q")
    assert config.vms[0].loss_for(3) == 30.0
    assert config.vms[1].loss_for(2) == 10.0


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({}, "needs one of loss"),
        ({"rate": "1 mbit", "delay": "1s"}, "rate cannot be combined"),
        ({"rate": "1 mbit", "variable_loss": 1}, "rate cannot be combined"),
        ({"loss": 100}, "less than 100"),
        ({"loss": 99.95}, "loss must be 0.0 to 99.9"),
        ({"loss": "25"}, "valid number"),
        ({"loss": -1}, "loss"),
        ({"rate": "500 kbps"}, "rate"),
        ({"rate": "1.0005 mbit"}, "whole number of kbit"),
        ({"rate": "1.5 kbit"}, "whole number of kbit"),
        ({"delay": "."}, "delay"),
        ({"delay": ".s"}, "delay"),
        ({"delay": True}, "delay"),
        ({"delay": "-5"}, "delay"),
        ({"delay": "1..5s"}, "delay"),
        ({"delay": "1s; reboot"}, "delay"),
        ({"loss": 1, "interface": "eth0 eth1"}, "interface"),
    ],
)
def test_bad_entries_are_rejected(entry, message):
    with pytest.raises(ValueError, match=message):
        parse_metadata(QoSMetadata, {"vms": [{"hostname": "vm-a", **entry}]}, "q")


class FakeMinimega:
    """minimega's qos state, by VM and interface, with the rules of its
    `internal/bridge/qos.go`, and the commands it was sent."""

    def __init__(self):
        self.qos: dict[tuple[str, int], dict[str, str]] = {
            ("vm-a", 0): {},
            ("vm-a", 1): {},
            ("vm-b", 0): {},
        }
        self.calls: list[tuple] = []
        self.refused: set[str] = set()  # commands and kinds that fail

    def vm_info(self):
        rows = []
        for vm in dict.fromkeys(name for name, _ in self.qos):
            taps = [
                f"{i}: " + " ".join(f"{k} {v}" for k, v in settings.items())
                for (name, i), settings in self.qos.items()
                if name == vm and settings
            ]
            rows.append(["1", vm, f"[{', '.join(taps)}]"])
        # one response for each cluster host
        return [
            {"Host": "head", "Header": ["id", "name", "qos"], "Tabular": rows},
            {"Host": "other", "Header": None, "Tabular": None},
        ]

    def _add(self, vm, interface, kind, value):
        self.calls.append((f"qos_add_{kind}", vm, interface, value))
        tap = self.qos[vm, interface]
        for k in {"rate"} if kind != "rate" else {"loss", "delay"}:
            tap.pop(k, None)
        if kind in self.refused:
            tap.clear()
            raise RuntimeError(f"tc refused {kind}")
        tap[kind] = value

    def qos_add_loss(self, vm, interface, percent):
        self._add(vm, interface, "loss", percent)

    def qos_add_delay(self, vm, interface, duration):
        self._add(vm, interface, "delay", duration)

    def qos_add_rate(self, vm, interface, bw, unit):
        self._add(vm, interface, "rate", f"{bw}{unit}")

    def clear_qos(self, vm, interface):
        self.calls.append(("clear_qos", vm, interface))
        if f"clear {vm}" in self.refused:
            raise RuntimeError("clear refused")
        self.qos[vm, interface].clear()


def qos(
    tmp_path,
    md: dict,
    count: int = 0,
    name: str = "qos",
    mm: FakeMinimega | None = None,
) -> QoS:
    component = QoS.__new__(QoS)
    component.name = name
    component.count = count
    component.base_dir = tmp_path
    component.exp_dir = tmp_path / "experiment"
    component.mm = mm or FakeMinimega()
    component.config = parse_metadata(QoSMetadata, md, "q")
    nodes = {"vm-a": ["eth0", "eth1"], "vm-b": ["eth0"]}
    component.experiment = Box(
        {
            "spec": {
                "topology": {
                    "nodes": [
                        {
                            "general": {"hostname": h},
                            "network": {"interfaces": [{"name": n} for n in ifaces]},
                        }
                        for h, ifaces in nodes.items()
                    ]
                }
            }
        }
    )
    return component


def vms(*entries: dict) -> dict:
    return {"vms": [{"hostname": "vm-a", **entry} for entry in entries]}


def test_start_applies_and_records(tmp_path):
    component = qos(tmp_path, vms({"interface": "eth1", "loss": 5, "delay": "10ms"}))
    component.start()

    assert component.mm.calls == [
        ("qos_add_loss", "vm-a", 1, "5.0"),
        ("qos_add_delay", "vm-a", 1, "10ms"),
    ]
    applied = json.loads((tmp_path / "qos_values_applied.json").read_text())
    assert applied == {"vm-a": {"interface": 1, "loss": 5.0, "delay": "10ms"}}


def test_variable_loss_past_the_limit_fails_at_that_count(tmp_path):
    component = qos(tmp_path, vms({"variable_loss": 50}), count=2)
    with pytest.raises(ValueError, match=r"loss of 100\.0 for vm-a is not between"):
        component.start()


# phenix executes only the cleanup stage after a failed configure stage, and for
# `phenix experiment scorch --cleanup`
UNDO = pytest.mark.parametrize("undo", ["stop", "cleanup"])


@UNDO
@pytest.mark.parametrize(
    "entries",
    [
        [{"loss": 5, "delay": "10ms"}],
        [{"rate": "1.5 mbit"}],
        [{"loss": 5}, {"delay": "10ms"}],  # one interface listed twice
        [{"loss": 5}, {"interface": 1, "rate": "2 gbit"}],
    ],
)
def test_undo_clears_what_start_applied_and_can_repeat(tmp_path, undo, entries):
    component = qos(tmp_path, vms(*entries))
    component.start()
    assert any(component.mm.qos.values())

    getattr(component, undo)()
    assert not any(component.mm.qos.values())

    component.mm.calls.clear()
    component.stop()
    component.cleanup()
    assert component.mm.calls == []


@UNDO
def test_undo_without_a_start_leaves_the_qos_of_others(tmp_path, undo):
    component = qos(tmp_path, vms({"delay": "50ms"}))
    component.mm.qos["vm-a", 0] = {"delay": "50ms"}  # even the same setting

    getattr(component, undo)()

    assert component.mm.calls == []


@UNDO
@pytest.mark.parametrize(
    ("theirs", "ours"),
    [
        ({"loss": "2"}, {"delay": "50ms"}),
        ({"delay": "10ms"}, {"delay": "50ms"}),
        ({"delay": "10ms", "loss": "2"}, {"loss": 5}),
        # minimega drops a rate for a delay, and the other way round
        ({"rate": "10mbit"}, {"delay": "50ms"}),
        ({"delay": "10ms", "loss": "2"}, {"rate": "1 mbit"}),
    ],
)
def test_undo_puts_back_what_was_set_before(tmp_path, undo, theirs, ours):
    component = qos(tmp_path, vms(ours))
    component.mm.qos["vm-a", 0] = dict(theirs)
    component.mm.qos["vm-a", 1] = {"rate": "3gbit"}

    component.start()
    assert component.mm.qos["vm-a", 0] != theirs
    getattr(component, undo)()

    assert component.mm.qos["vm-a", 0] == theirs
    assert component.mm.qos["vm-a", 1] == {"rate": "3gbit"}


@UNDO
@pytest.mark.parametrize(
    ("changed", "left"),
    [
        ({}, {}),  # cleared
        ({"delay": "70ms"}, {"delay": "70ms"}),  # replaced
        ({"rate": "1mbit"}, {"rate": "1mbit"}),
        # one of ours is left, and the delay that ours replaced comes back
        ({"delay": "50ms", "loss": "3"}, {"delay": "10ms", "loss": "3"}),
    ],
)
def test_undo_keeps_what_was_changed_during_the_run(tmp_path, undo, changed, left):
    component = qos(tmp_path, vms({"delay": "50ms"}))
    component.mm.qos["vm-a", 0] = {"delay": "10ms"}
    component.start()

    component.mm.qos["vm-a", 0] = dict(changed)
    getattr(component, undo)()

    assert component.mm.qos["vm-a", 0] == left


@pytest.mark.parametrize("first", ["slow", "other"])
@pytest.mark.parametrize("entry", [{"loss": 5}, {"delay": "90ms"}, {"rate": "1 mbit"}])
def test_two_components_on_one_interface_undo_only_their_own(tmp_path, first, entry):
    mm = FakeMinimega()
    mm.qos["vm-a", 0] = {"loss": "2"}
    slow = qos(tmp_path, vms({"delay": "50ms"}), name="slow", mm=mm)
    other = qos(tmp_path, vms(entry), name="other", mm=mm)

    # what the interface has while only the second one to stop is on
    second = other if first == "slow" else slow
    second.start()
    alone = dict(mm.qos["vm-a", 0])
    second.stop()

    slow.start()
    other.start()
    (slow if first == "slow" else other).stop()
    assert mm.qos["vm-a", 0] == alone
    second.cleanup()
    assert mm.qos["vm-a", 0] == {"loss": "2"}


def test_start_undoes_what_a_killed_run_left(tmp_path):
    mm = FakeMinimega()
    mm.qos["vm-a", 0] = {"loss": "2"}
    qos(tmp_path, vms({"delay": "50ms"}, {"interface": 1, "loss": 9}), mm=mm).start()

    again = qos(tmp_path, vms({"delay": "20ms"}), mm=mm)
    again.start()
    assert mm.qos["vm-a", 0] == {"loss": "2", "delay": "20ms"}
    assert mm.qos["vm-a", 1] == {}
    again.stop()

    assert mm.qos["vm-a", 0] == {"loss": "2"}


@UNDO
def test_a_start_that_fails_halfway_is_undone(tmp_path, undo):
    mm = FakeMinimega()
    mm.qos["vm-b", 0] = {"loss": "2"}
    md = {
        "vms": [{"hostname": "vm-a", "loss": 5}, {"hostname": "vm-b", "delay": "50ms"}]
    }
    component = qos(tmp_path, md, mm=mm)
    mm.refused = {"delay"}

    with pytest.raises(RuntimeError, match="tc refused delay"):
        component.start()
    # minimega cleared the interface with its refusal
    assert mm.qos["vm-b", 0] == {"loss": "2"}
    assert mm.qos["vm-a", 0] == {"loss": "5.0"}

    getattr(component, undo)()
    assert mm.qos == {("vm-a", 0): {}, ("vm-a", 1): {}, ("vm-b", 0): {"loss": "2"}}


@UNDO
def test_a_failed_start_of_an_interface_listed_twice_is_undone(tmp_path, undo):
    mm = FakeMinimega()
    mm.refused = {"delay"}
    component = qos(tmp_path, vms({"rate": "1 mbit"}, {"delay": "50ms"}), mm=mm)

    with pytest.raises(RuntimeError, match="tc refused delay"):
        component.start()
    getattr(component, undo)()

    assert not any(mm.qos.values())


@UNDO
def test_a_start_that_is_killed_halfway_is_undone(tmp_path, undo):
    class Killed(BaseException):
        pass

    def kill(*_):
        raise Killed

    mm = FakeMinimega()
    mm.qos["vm-a", 0] = {"rate": "10mbit"}  # which the loss replaces
    component = qos(tmp_path, vms({"loss": 5, "delay": "50ms"}), mm=mm)
    mm.qos_add_delay = kill

    with pytest.raises(Killed):
        component.start()
    assert mm.qos["vm-a", 0] == {"loss": "5.0"}
    getattr(component, undo)()

    assert mm.qos["vm-a", 0] == {"rate": "10mbit"}


def test_undo_goes_on_after_an_interface_that_fails_and_can_be_repeated(tmp_path):
    md = {"vms": [{"hostname": "vm-a", "loss": 5}, {"hostname": "vm-b", "loss": 5}]}
    component = qos(tmp_path, md)
    component.start()
    component.mm.refused = {"clear vm-a"}

    with pytest.raises(RuntimeError, match="interface 0 on node vm-a: clear refused"):
        component.stop()
    assert component.mm.qos["vm-b", 0] == {}

    component.mm.refused = set()
    component.cleanup()
    assert not any(component.mm.qos.values())


@UNDO
def test_undo_forgets_a_vm_that_is_gone(tmp_path, undo):
    component = qos(tmp_path, vms({"loss": 5}))
    component.start()
    component.mm.calls.clear()
    del component.mm.qos["vm-a", 0], component.mm.qos["vm-a", 1]

    getattr(component, undo)()

    assert component.mm.calls == []
