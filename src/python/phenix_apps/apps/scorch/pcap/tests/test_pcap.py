from pathlib import Path

import pytest
from box import Box
from pydantic import ValidationError

from phenix_apps.apps.scorch.app import parse_metadata, validate_metadata
from phenix_apps.apps.scorch.pcap.pcap import (
    PCAP,
    PCAPMetadata,
    dos_targets_for_run,
    run_order_warnings,
    split_by_host,
)
from phenix_apps.common.logger import logger
from phenix_apps.testing.readme import readme_components

README = Path(__file__).parents[1] / "README.md"


def readme_examples() -> list[dict]:
    return readme_components(README, "pcap")


def test_readme_has_examples():
    assert len(readme_examples()) == 2


@pytest.mark.parametrize("cmp", readme_examples(), ids=lambda c: c["name"])
def test_readme_examples_are_valid_and_clean(cmp):
    _, warnings = validate_metadata(PCAPMetadata, cmp["metadata"], cmp["name"])
    assert warnings == []


def test_readme_filebeat_input_matches_the_output():
    (cmp,) = [c for c in readme_examples() if "filebeat.inputs" in c["metadata"]]
    (fb_input,) = cmp["metadata"]["filebeat.inputs"]

    # convert_to_json writes <host>-<iface>.jsonl
    assert fb_input["paths"] == ["*.jsonl"]
    # a drop_event without a condition would drop every event
    (drop,) = [p for p in fb_input["processors"] if "drop_event" in p]
    assert drop == {"drop_event": {"when": {"has_fields": ["scorch.pcap.index._type"]}}}


def test_defaults_match_the_old_code():
    config = parse_metadata(PCAPMetadata, {"vms": [{"hostname": "aa"}]}, "p")

    assert config.vms[0].interface == 0
    assert config.dedupe is True
    assert config.create_merged_pcap is False
    assert config.convert_to_json is False
    assert config.filter is None
    assert config.snaplen is None
    assert config.merge_timeout == 60.0
    assert config.tshark_timeout == 120.0


def test_convert_to_json_old_name_is_a_deprecated_alias():
    logged: list[str] = []
    sink = logger.add(logged.append, level="WARNING")
    md = {"vms": [{"hostname": "aa"}], "convertToJSON": True}

    try:
        config, warnings = validate_metadata(PCAPMetadata, md, "p")
    finally:
        logger.remove(sink)

    assert config.convert_to_json is True
    assert warnings == []
    assert "convertToJSON' is deprecated" in "".join(logged)
    # the new name wins when both are given
    both = {**md, "convert_to_json": False}
    assert parse_metadata(PCAPMetadata, both, "p").convert_to_json is False


@pytest.mark.parametrize("interface", [0, 1, "eth1"])
def test_interface_forms(interface):
    md = {"vms": [{"hostname": "aa", "interface": interface}]}
    assert parse_metadata(PCAPMetadata, md, "p").vms[0].interface == interface


@pytest.mark.parametrize(
    ("md", "message"),
    [
        ({}, "vms: Field required"),
        ({"vms": [{"hostname": "aa"}], "snaplen": -1}, "snaplen"),
        ({"vms": [{"hostname": "aa"}], "filter": "port 22' or '1"}, "filter"),
        ({"vms": [{"hostname": "a;reboot"}]}, r"vms\.0\.hostname"),
        ({"vms": [{"hostname": "aa", "interface": -1}]}, r"vms\.0\.interface"),
        ({"vms": [{"hostname": "aa", "interface": "x" * 16}]}, r"vms\.0\.interface"),
        ({"vms": [{"hostname": "aa"}], "snaplen": "1500"}, "snaplen"),
        ({"vms": []}, "vms: List should have at least 1 item"),
        (
            {"vms": [{"hostname": "aa"}, {"hostname": "aa", "interface": 0}]},
            "captured more than once: aa 0",
        ),
        ({"vms": [{"hostname": "aa"}], "filter": 80}, "filter"),
        ({"vms": [{"hostname": "aa"}], "filter": "  "}, "filter"),
        ({"vms": [{"hostname": "aa"}], "convert_to_json": None}, "convert_to_json"),
        ({"vms": [{"hostname": "aa"}], "dedupe": "maybe"}, "dedupe"),
        ({"vms": [{"hostname": "aa"}], "merge_timeout": 0}, "merge_timeout"),
        ({"vms": [{"hostname": "aa"}], "tshark_timeout": -1}, "tshark_timeout"),
    ],
)
def test_bad_metadata_is_rejected(md, message):
    with pytest.raises(ValueError, match=message):
        parse_metadata(PCAPMetadata, md, "p")


def test_unknown_vm_key_only_warns():
    md = {"vms": [{"hostname": "aa", "iface": "eth1"}]}
    _, warnings = validate_metadata(PCAPMetadata, md, "p")

    assert warnings == [
        "vms.0.iface: unknown key, ignored. Fix: remove it (did you mean 'interface'?)"
    ]


def test_split_by_host_matches_whole_hostnames():
    paths = [Path("load1-0.pcap"), Path("load10-0.pcap"), Path("load1-a-0.pcap")]
    host_of = {
        "load1-0.pcap": "load1",
        "load10-0.pcap": "load10",
        "load1-a-0.pcap": "load1-a",
    }

    targets, others = split_by_host(paths, host_of, ["load1"])

    assert targets == [Path("load1-0.pcap")]
    assert others == [Path("load10-0.pcap"), Path("load1-a-0.pcap")]


def test_dos_targets_only_from_a_disruption_in_this_run():
    comps = [
        Box(
            name=n,
            type="disruption",
            metadata={"current_disruption": d, "dos": {"targets": [{"hostname": h}]}},
        )
        for n, d, h in [("base", "baseline", "x"), ("dos", "dos", "load5")]
    ]

    assert dos_targets_for_run(comps, {"start": ["base"], "stop": []}) == []
    assert dos_targets_for_run(comps, {"start": ["base", "dos"]}) == ["load5"]
    assert dos_targets_for_run(comps, {"loop": {"start": ["dos"]}}) == ["load5"]
    assert dos_targets_for_run(comps, {"start": ["other"]}) == []


def test_dos_targets_loop_null_and_nested_loops():
    comp = Box(
        name="dos",
        type="disruption",
        metadata={"current_disruption": "dos", "dos": {"targets": [{"hostname": "x"}]}},
    )

    assert dos_targets_for_run([comp], {"start": ["dos"], "loop": None}) == ["x"]
    assert dos_targets_for_run([comp], {"loop": None}) == []
    nested = {"loop": {"start": [], "loop": {"start": ["dos"]}}}
    assert dos_targets_for_run([comp], nested) == ["x"]


def test_dos_targets_from_a_disruption_without_a_type():
    # phenix core defaults an omitted type to the name
    comp = Box(
        name="disruption",
        metadata={"current_disruption": "dos", "dos": {"targets": [{"hostname": "x"}]}},
    )

    assert dos_targets_for_run([comp], {"start": ["disruption"]}) == ["x"]


def test_run_order_warnings():
    comps = [Box(name="pcap"), Box(name="c", type="collector")]

    ok = {"start": ["pcap"], "stop": ["pcap", "c"]}
    assert run_order_warnings("pcap", comps, ok) == []
    assert run_order_warnings("pcap", comps, {"loop": {**ok}}) == []

    (w,) = run_order_warnings("pcap", comps, {"start": ["pcap"], "stop": ["c", "pcap"]})
    assert "collector ['c'] runs before 'pcap'" in w
    (w,) = run_order_warnings(
        "pcap", comps, {"start": [], "stop": ["pcap"], "loop": None}
    )
    assert "not in a 'start' stage list" in w
    assert len(run_order_warnings("pcap", comps, {})) == 2


class FakeMM:
    """The captures of a minimega namespace with two cluster hosts, and the
    commands it was sent. An `old` one has no capture IDs."""

    def __init__(self, old=False):
        self.old = old
        self.captures: list[dict] = []
        self.calls: list[tuple] = []
        self.broken: set[str] = set()  # interfaces whose capture cannot end
        self.silent: set[str] = set()  # hosts that do not answer a mesh send
        self.ids = 0

    def add(self, interface, path, host="head"):
        self.ids += 1
        self.captures.append(
            {"interface": interface, "id": str(self.ids), "path": path, "host": host}
        )

    @property
    def paths(self):
        return [c["path"] for c in self.captures]

    def capture(self):
        columns = ["interface", *([] if self.old else ["id"]), "path"]
        return [
            {
                "Host": host,
                "Header": columns,
                "Tabular": [
                    [c[k] for k in columns] for c in self.captures if c["host"] == host
                ],
            }
            for host in ("head", "other")
        ]

    def echo(self, text):
        return [{"Host": "head", "Response": text}]

    def _end(self, match):
        ended = [c for c in self.captures if match(c)]
        if not ended:
            raise RuntimeError("no capture")
        if self.broken & {c["interface"] for c in ended}:
            raise RuntimeError("bridge is gone")
        self.captures = [c for c in self.captures if c not in ended]

    def capture_pcap_delete_id(self, id_):
        self._end(lambda c: c["id"] == id_ and c["host"] == "head")

    def mesh_send(self, host, command):
        *words, id_ = command.split()
        assert words == ["capture", "pcap", "delete", "id"]
        if host in self.silent:
            return
        self._end(lambda c: c["id"] == id_ and c["host"] == host)

    def capture_pcap_delete_vm(self, vm, interface):
        self._end(lambda c: c["interface"] == f"{vm}:{interface}")

    def capture_pcap_filter(self, bpf):
        self.calls.append(("filter", bpf))

    def capture_pcap_snaplen(self, size):
        self.calls.append(("snaplen", size))

    def capture_pcap_vm(self, vm, interface, path):
        assert path not in self.paths, "minimega refuses a file that is written to"
        self.calls.append(("capture", vm, interface))
        self.add(f"{vm}:{interface}", path)
        Path(path).write_bytes(b"pcap")


def component(mm, tmp_path, *vms, name="pcap", run=0, count=0, **metadata):
    comp = object.__new__(PCAP)
    comp.mm, comp.name, comp.run, comp.files_dir = mm, name, run, tmp_path
    comp.base_dir = tmp_path / f"scorch/run-{run}/{name}/loop-0-count-{count}"
    comp.base_dir.mkdir(parents=True, exist_ok=True)
    comp._check_run_order = lambda: None
    comp.get_host_and_iface = lambda cfg: (cfg["hostname"], cfg["interface"])
    comp.config = PCAPMetadata.model_validate(
        {"vms": [vm if isinstance(vm, dict) else {"hostname": vm} for vm in vms]}
        | metadata
    )
    return comp


def started(comp):
    """Run the start stage, with the status file that execute_stage writes."""
    comp.start()
    (comp.base_dir / "start-2026-01-01T00-00-00Z.json").touch()
    return comp


@pytest.fixture
def capinfos(monkeypatch):
    monkeypatch.setattr(
        "phenix_apps.common.utils.pcap_capinfos",
        lambda path: {"File type": "Wireshark/tcpdump/... - pcap"},
    )


def test_start_applies_per_vm_options_then_resets_them(tmp_path):
    mm = FakeMM()
    bb = {"hostname": "bb", "filter": "ip proto tcp", "snaplen": 0}
    component(mm, tmp_path, "aa", bb, filter="port 80", snaplen=128).start()

    assert mm.calls == [
        ("filter", "'port 80'"),
        ("snaplen", 128),
        ("capture", "aa", 0),
        ("filter", "'ip proto tcp'"),
        ("snaplen", 0),
        ("capture", "bb", 0),
        # reset: a match-all filter (never "", which minimega drops under a
        # namespace) and minimega's default snaplen
        ("filter", "'len >= 0'"),
        ("snaplen", 0),
    ]


OTHERS = [
    ("aa:0", "/phenix/images/exp/files/aa-0.pcap", "head"),  # from the phenix UI
    ("aa:0", "SCORCH/run-0/mm/loop-0-count-0/aa.pcap", "other"),
    ("aa:0", "SCORCH/run-0/pcap-2/loop-0-count-0/aa-0.pcap", "head"),
    ("", "SCORCH/run-0/mm/loop-0-count-0/phenix.pcap", "head"),  # a bridge capture
]


def add_others(mm, tmp_path):
    for interface, path, host in OTHERS:
        mm.add(interface, path.replace("SCORCH", f"{tmp_path}/scorch"), host)
    return list(mm.paths)


# phenix executes only the cleanup stage after a failed configure stage, and for
# `phenix experiment scorch --cleanup`
UNDO = pytest.mark.parametrize("undo", ["stop", "cleanup"])


@UNDO
@pytest.mark.usefixtures("capinfos")
def test_undo_ends_the_captures_of_the_component_alone(tmp_path, undo):
    mm = FakeMM()
    others = add_others(mm, tmp_path)
    comp = started(component(mm, tmp_path, "aa", {"hostname": "aa", "interface": 1}))
    assert len(mm.captures) == len(others) + 2

    getattr(comp, undo)()
    assert mm.paths == others

    # again, and the captured files stay
    comp.stop()
    comp.cleanup()
    assert mm.paths == others
    assert (comp.base_dir / "aa-0.pcap").is_file()


@UNDO
def test_undo_without_a_start_leaves_the_captures_of_others(tmp_path, undo):
    mm = FakeMM()
    others = add_others(mm, tmp_path)

    getattr(component(mm, tmp_path, "aa"), undo)()

    assert mm.paths == others


@pytest.mark.usefixtures("capinfos")
def test_two_components_end_their_own_capture_of_one_interface(tmp_path):
    mm = FakeMM()
    one = started(component(mm, tmp_path, "aa", name="one"))
    two = started(component(mm, tmp_path, "aa", name="two"))

    one.stop()
    assert mm.paths == [str(two.base_dir / "aa-0.pcap")]
    one.cleanup()
    two.cleanup()
    assert mm.paths == []


def test_cleanup_ends_the_captures_of_every_count_and_loop(tmp_path):
    # --cleanup executes the stage as count 0 of loop 0
    mm = FakeMM()
    component(mm, tmp_path, "aa", count=3).start()
    mm.add("aa:1", f"{tmp_path}/scorch/run-0/pcap/loop-1-count-2/aa-1.pcap", "other")

    component(mm, tmp_path, "aa").cleanup()

    assert mm.paths == []


def test_start_ends_what_a_killed_run_left(tmp_path):
    mm = FakeMM()
    others = add_others(mm, tmp_path)
    component(mm, tmp_path, "aa", "bb").start()

    comp = component(mm, tmp_path, "aa")
    comp.start()

    assert mm.paths == [*others, str(comp.base_dir / "aa-0.pcap")]


@UNDO
def test_undo_goes_on_after_a_capture_that_does_not_end(tmp_path, undo):
    mm = FakeMM()
    comp = started(component(mm, tmp_path, "aa", "bb"))
    mm.broken = {"aa:0"}

    with pytest.raises(RuntimeError, match=r"failed to stop .* aa:0 .*bridge is gone"):
        getattr(comp, undo)()
    assert mm.paths == [str(comp.base_dir / "aa-0.pcap")]

    mm.broken = set()
    comp.cleanup()
    assert mm.paths == []


def test_cleanup_fails_when_a_cluster_host_does_not_answer(tmp_path):
    mm = FakeMM()
    path = f"{tmp_path}/scorch/run-0/pcap/loop-0-count-0/aa-0.pcap"
    mm.add("aa:0", path, "other")
    mm.silent = {"other"}

    with pytest.raises(RuntimeError, match=f"aa:0 to {path}: minimega still lists it"):
        component(mm, tmp_path, "aa").cleanup()


def test_undo_with_a_minimega_without_capture_ids(tmp_path):
    mm = FakeMM(old=True)
    mm.add("aa:1", "/theirs.pcap")
    comp = started(component(mm, tmp_path, "aa"))
    mm.add("aa:0", str(comp.base_dir / "again.pcap"))  # ends with the first one

    comp.cleanup()
    assert mm.paths == ["/theirs.pcap"]

    # it cannot end one of two captures of an interface, so it says which other
    # one it ends
    logged: list[str] = []
    sink = logger.add(logged.append, level="WARNING")
    comp.start()
    mm.add("aa:0", "/too.pcap")
    comp.cleanup()
    logger.remove(sink)

    assert mm.paths == ["/theirs.pcap"]
    assert "also stops the capture to /too.pcap" in "".join(logged)


@pytest.mark.usefixtures("capinfos")
def test_stop_processes_the_files_that_cleanup_left(tmp_path):
    comp = started(component(FakeMM(), tmp_path, "aa"))
    comp.cleanup()

    comp.stop()

    assert (comp.base_dir / "pcap_metadata.json").is_file()


def test_stop_fails_when_a_file_of_a_finished_start_is_missing(tmp_path):
    mm = FakeMM()
    comp = started(component(mm, tmp_path, "aa"))
    mm.captures.clear()
    (comp.base_dir / "aa-0.pcap").unlink()

    with pytest.raises(RuntimeError, match="PCAP file doesn't exist"):
        comp.stop()


@pytest.mark.parametrize("stage", ["start", "stop", "cleanup"])
def test_only_cleanup_works_without_the_wireshark_tools(monkeypatch, stage):
    def init(self, typ):
        self.stage = stage

    executed = []
    monkeypatch.setattr("phenix_apps.apps.scorch.ComponentBase.__init__", init)
    monkeypatch.setattr(PCAP, "execute_stage", lambda self: executed.append(stage))
    monkeypatch.setattr("shutil.which", lambda command: None)

    if stage == "cleanup":
        PCAP()
        assert executed == ["cleanup"]
    else:
        with pytest.raises(RuntimeError, match="'tshark' is unavailable"):
            PCAP()


@pytest.mark.parametrize("bad", ["a\\b", "a#b", "it's", 'say "x"', "a\nb"])
def test_filter_minimega_would_misread_is_rejected(bad):
    with pytest.raises(ValidationError):
        PCAPMetadata.model_validate({"vms": [{"hostname": "aa"}], "filter": bad})
