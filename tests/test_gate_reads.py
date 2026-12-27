"""A gate reads only what its freshness row lists (#400).

A recorded pass stays good until an input in the gate's `gate_inputs` row
(engine/reference/invalidation.yaml) changes, so a file the gate reads and
the row leaves out can change under a pass that still reads fresh.
engine/lib/gatereads.py records what a gate reads and names each such file.

The check itself runs where the gates do: faults.run_rung holds every gate on
a corpus rung's untouched reference to its row, so the corpus shards and the
harden faults lane cover every gate a manifest names. This file holds the
rest: that the manifests do name every gate but `release`, `release` itself
on the committed blocks, that a planted read is caught however it is made,
and that each entry in gatereads.ALLOWED is still needed.
"""
from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CORPUS = REPO / "corpus"
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))

import check_harden  # noqa: E402
import check_macro_lib  # noqa: E402
import check_top_harden  # noqa: E402
import faults  # noqa: E402
import gate as gate_mod  # noqa: E402
import gatereads  # noqa: E402
import statelib  # noqa: E402
import ttship  # noqa: E402

# A committed block with every gate recorded, for each skill's release.
RELEASED = {"vde": "blocks/counter", "ade": "blocks/r2r_dac/analog",
            "msde": "blocks/r2r_dac"}


@pytest.fixture(scope="module")
def imap() -> dict:
    return statelib.load_map()


@pytest.fixture(scope="module")
def gates() -> dict:
    return gate_mod.load_gates(gate_mod.DEFAULT_GATES)


def _committed(block: str, tmp: Path) -> Path:
    """The block's tracked files alone: no working tree leftovers."""
    names = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z", "--", block], check=True,
        capture_output=True).stdout.decode().split("\0")
    for name in filter(None, names):
        src = REPO / name
        if src.is_file():
            (tmp / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp / name).write_bytes(src.read_bytes())
    return tmp / block


def _stand_in_run(ws: Path, harden: str) -> None:
    """A harden run with empty views (a real one is not tracked), and one of
    each file a block may add for the Tiny Tapeout repo, so release goes on
    to stage it."""
    top = json.loads((ws / harden / "config.json").read_text())["DESIGN_NAME"]
    run = ws / harden / "runs" / "run"
    files = {run / "resolved.json": json.dumps(
        {"DESIGN_NAME": top, "PDK": "gf180mcuD", "PDK_ROOT": "/none",
         "meta": {"version": 1, "librelane_version": "3.0.0"}})}
    for view in ("gds/{}.gds", "lef/{}.lef", "pnl/{}.pnl.v", "nl/{}.nl.v",
                 "sdf/{}.sdf", "spef/{}.spef"):
        files[run / "final" / view.format(top)] = f"{top}\n"
    for name in ("LICENSE", "docs/info.md", "tt/docs/info.md"):
        files[ws / name] = "stand-in\n"
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


@pytest.fixture(scope="module")
def release_reads(tmp_path_factory, gates) -> dict:
    """{skill: (workspace, reads)} of release on each committed block, with
    a stand-in harden run where the skill hardens. It fails on a stand-in run,
    after it has read the spec, the reports and the records it judges and
    staged the submission. ade has none, so there it passes."""
    out = {}
    with pytest.MonkeyPatch.context() as m:
        m.setattr(ttship, "librelane_pdk_hash", lambda *_: "0" * 40)
        for skill, block in RELEASED.items():
            ws = _committed(block, tmp_path_factory.mktemp(skill))
            if skill in ttship.HARDEN_DIR:
                _stand_in_run(ws, ttship.HARDEN_DIR[skill])
            with gatereads.Recorder(ws) as rec:
                faults.run_gate(ws, "release", gates, skill)
            out[skill] = (ws, rec.reads)
    return out


def test_a_corpus_manifest_names_every_gate_with_a_row_but_release(
        imap, gates):
    for skill, rows in imap["gate_inputs"].items():
        run = set()
        for path in sorted((CORPUS / skill).glob("*/faults/manifest.yaml")):
            run |= set(faults._reference_gates(
                faults.load_manifest(path.parents[1]), skill, gates))
        assert set(rows) - run == {"release"}, \
            f"{skill}: a gate no corpus rung runs has its reads unchecked"
        assert set(gates[skill]) == set(rows), \
            f"{skill}: gates.yaml and gate_inputs name different gates"


@pytest.mark.parametrize("skill", sorted(RELEASED))
def test_release_reads_only_what_its_row_lists(skill, release_reads, imap):
    ws, reads = release_reads[skill]
    spec = "analog/spec/spec.yaml" if skill == "msde" else "spec/spec.yaml"
    assert {"state.json", spec} <= set(reads), \
        "release stopped before it read what it judges"
    assert [v["msg"] for v in gatereads.unlisted(
        skill, "release", ws, reads, imap)] == []


# Kinds of the row that release does not open itself: it judges them by the
# records of the gates that do. (msde docs_info: the stand-in run has a
# tt/docs/info.md, which release takes before docs/info.md. ade pdk_version is
# not here: a release that passes reads it for the attestation.)
RELEASE_BY_RECORD = {
    "vde": set(),
    "ade": {"netlist", "layout", "sizing"},
    "msde": {"analog_layout", "analog_netlist", "analog_sizing",
             "analog_side_spec", "digital_side_spec", "docs_info"}}


@pytest.mark.parametrize("skill", sorted(RELEASED))
def test_release_fails_without_any_one_kind_of_its_row(
        skill, release_reads, imap):
    """#400 found vde release without spec_yaml."""
    ws, reads = release_reads[skill]
    unseen = set()
    for kind in imap["gate_inputs"][skill]["release"]:
        short = copy.deepcopy(imap)
        short["gate_inputs"][skill]["release"].remove(kind)
        if not gatereads.unlisted(skill, "release", ws, reads, short):
            unseen.add(kind)
    assert unseen == RELEASE_BY_RECORD[skill], (
        "if only ade pdk_version is extra, its release did not pass: record "
        f"the stale gates of {RELEASED['ade']} again")


READS = {
    "opened": "open(ws / 'spec/extra.yaml').read()",
    "pathlib": "(ws / 'spec' / 'extra.yaml').read_text()",
    "relative": "os.chdir(ws); open('spec/extra.yaml').read()",
    "tool": "subprocess.run(['cat', 'spec/extra.yaml'], cwd=ws, "
            "stdout=subprocess.DEVNULL, check=True)",
    "tool option": "subprocess.run(['true', '--cfg=' + str(ws / "
                   "'spec/extra.yaml')], check=True)",
    "tool in a shell": "os.system('cat ' + str(ws / 'spec/extra.yaml') + "
                       "' > /dev/null')",
    "opened to update": "open(ws / 'spec/extra.yaml', 'r+').close()",
    "link out of the block":
        "(ws / 'spec/extra.yaml').rename(ws.parent / 'elsewhere.yaml'); "
        "(ws / 'spec/extra.yaml').symlink_to(ws.parent / 'elsewhere.yaml'); "
        "open(ws / 'spec/extra.yaml').read()",
    "deck include": "(ws / 'log').mkdir(exist_ok=True); "
                    "(ws / 'log/d.cir').write_text("
                    "'* deck\\n.include ' + str(ws / 'spec/extra.yaml') + "
                    "'\\n'); subprocess.run(['true', 'log/d.cir'], cwd=ws, "
                    "check=True)",
}
PLANTED_CHECK = """\
import os, subprocess
from pathlib import Path


def run(argv):
    ws = Path(argv[1])
    {read}
    return {{"status": "pass", "violations": []}}, None
"""


def _planted_rung(tmp_path: Path) -> Path:
    rung = tmp_path / "corpus" / "vde" / "widget"
    files = {
        "spec.md": "# widget\n",
        "spec.yaml": "top: widget\nrequirements: []\n",
        "rtl/widget.v": "module widget; endmodule\n",
        "tb/test_widget.py": "# a test module\n",
        "faults/manifest.yaml":
            "version: 1\nfaults:\n  - name: f\n    gate: lint\n"
            "    plant: plant_f.py\n    expect: {status: pass}\n",
        "faults/plant_f.py": "def plant(ws):\n    pass\n",
    }
    for name, text in files.items():
        (rung / name).parent.mkdir(parents=True, exist_ok=True)
        (rung / name).write_text(text, encoding="utf-8")
    return rung


def _run_planted(tmp_path, monkeypatch, read: str) -> list[str]:
    """faults.run_rung's problems with a lint gate that also does `read`."""
    checks = tmp_path / "checks"
    checks.mkdir()
    (checks / "check_planted.py").write_text(
        PLANTED_CHECK.format(read=read), encoding="utf-8")

    def run_gate(ws, gate_name, gates, skill, alone=False):
        (ws / "spec").mkdir(exist_ok=True)
        report = gate_mod.run_report_for_gate({"tool": "planted"}, ws, checks)
        return report, {"status": report["status"], "failing": []}

    make = faults.make_scratch_workspace

    def with_extra(*args, **kw):
        ws = make(*args, **kw)
        (ws / "spec" / "extra.yaml").write_text("limit: 3\n", encoding="utf-8")
        return ws

    monkeypatch.setattr(faults, "run_gate", run_gate)
    monkeypatch.setattr(faults, "make_scratch_workspace", with_extra)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "scratch"
    root.mkdir()
    return faults.run_rung(root, _planted_rung(tmp_path), "vde",
                           gates={})["problems"]


@pytest.mark.parametrize("how", sorted(READS))
def test_a_planted_unlisted_read_fails_naming_gate_and_file(
        how, tmp_path, monkeypatch):
    problems = _run_planted(tmp_path, monkeypatch, READS[how])
    assert len(problems) == 1, problems
    assert problems[0].startswith("widget: vde lint read spec/extra.yaml (")
    assert "vde.lint in engine/reference/invalidation.yaml" in problems[0]


def test_the_planted_read_passes_once_the_row_lists_it(
        tmp_path, monkeypatch, imap):
    fixed = copy.deepcopy(imap)
    fixed["artifact_kinds"]["extra"] = {"path": "spec/extra.yaml",
                                        "norm": "json_canonical"}
    fixed["gate_inputs"]["vde"]["lint"].append("extra")
    monkeypatch.setattr(statelib, "load_map", lambda path=None: fixed)
    assert _run_planted(tmp_path, monkeypatch, READS["opened"]) == []


def test_a_file_the_gate_makes_itself_is_not_an_input(tmp_path, monkeypatch):
    assert _run_planted(
        tmp_path, monkeypatch,
        "(ws / 'log').mkdir(exist_ok=True); "
        "(ws / 'log/a.txt').write_text('x'); "
        "subprocess.run(['cp', 'log/a.txt', 'log/b.txt'], cwd=ws, check=True)"
        "; open(ws / 'log/a.txt').read(); open(ws / 'log/b.txt').read()") == []


REMAKE = ("(ws / 'spec/extra.yaml').unlink(); "
          "subprocess.run(['touch', 'spec/extra.yaml'], cwd=ws, check=True); "
          "open(ws / 'spec/extra.yaml').read()")


def test_a_file_the_gate_deletes_and_remakes_is_not_an_input(
        tmp_path, monkeypatch):
    """As cosim does with the last run's reports/cosim_measures.json."""
    assert _run_planted(tmp_path, monkeypatch, REMAKE) == []


def test_a_file_read_before_the_gate_remakes_it_is_an_input(
        tmp_path, monkeypatch):
    problems = _run_planted(tmp_path, monkeypatch,
                            READS["opened"] + "; " + REMAKE)
    assert len(problems) == 1, problems


# How each kind of text a tool is given names another file. {d} is the
# directory both are in, {f} the file's name.
NAMES = {
    **{s: [".include '{f}'", ".inc {d}/{f}", ".lib {f} typical"]
       for s in (".spice", ".cir", ".sp", ".net", ".ckt", ".cdl")},
    **{s: ['`include "{f}"'] for s in (".v", ".sv", ".vh", ".svh")},
    **{s: ["source {f}", "source {d}/{f}", "read_verilog -sv -I{d} a.v {f}",
           "read_liberty -corner tt {f}; puts x", "gds read {f}",
           "set where {d}\nsource $where/{f}", "if {{1}} {{ read_sdc {f} }}"]
       for s in (".tcl", ".ys")},
    ".sby": ["[script]\nprep\n[files]\n{f}", "[files]\na.v {d}/{f}\n[engines]"],
    ".json": ['{{"DESIGN_NAME": "a", "VERILOG_FILES": ["dir::{f}"]}}',
              '{{"DESIGN_NAME": "a", "MACROS": {{"m": {{"gds": "{d}/{f}"}}}}}}'],
}


def test_every_suffix_that_can_name_a_file_is_followed():
    assert set(NAMES) == set(gatereads._INCLUDES)


@pytest.mark.parametrize("suffix, line", [
    (s, line) for s, lines in NAMES.items() for line in lines])
def test_a_file_named_in_a_tools_input_is_read(suffix, line, tmp_path):
    ws, d = tmp_path / "ws", tmp_path / "ws" / "in"
    d.mkdir(parents=True)
    (d / "extra.x").write_text("x\n", encoding="utf-8")
    (d / f"main{suffix}").write_text(
        "* a comment\n" * (suffix in (".spice", ".cir"))
        + line.format(d=d, f="extra.x") + "\n", encoding="utf-8")
    with gatereads.Recorder(ws) as rec:
        subprocess.run(["true", f"in/main{suffix}"], cwd=ws, check=True)
    assert set(rec.reads) == {f"in/main{suffix}", "in/extra.x"}


def test_a_name_in_a_comment_or_in_other_json_is_not_a_read(tmp_path):
    (tmp_path / "extra.x").write_text("x\n", encoding="utf-8")
    (tmp_path / "a.tcl").write_text("# source extra.x\n", encoding="utf-8")
    (tmp_path / "a.json").write_text('{"files": ["extra.x"]}\n',
                                     encoding="utf-8")
    with gatereads.Recorder(tmp_path) as rec:
        subprocess.run(["true", "a.tcl", "a.json"], cwd=tmp_path, check=True)
    assert set(rec.reads) == {"a.tcl", "a.json"}


def _files_unlisted(skill, gate, ws, reads, imap) -> list[str]:
    return [v["file"] for v in gatereads.unlisted(
        skill, gate, ws, dict.fromkeys(reads, "opened"), imap)]


def test_a_pdk_file_needs_a_pdk_kind(tmp_path, monkeypatch, imap):
    pdk = tmp_path / "pdk"
    (pdk / "models").mkdir(parents=True)
    (pdk / "models" / "a.lib").write_text("x\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(statelib, "pdk_root", lambda: pdk)
    with gatereads.Recorder(ws) as rec:
        (pdk / "models" / "a.lib").read_text()
    name = f"{statelib.PDK_PREFIX}/models/a.lib"
    assert set(rec.reads) == {name}
    assert "pdk_version" in imap["gate_inputs"]["vde"]["synth"]
    assert _files_unlisted("vde", "synth", ws, rec.reads, imap) == []
    short = copy.deepcopy(imap)
    short["gate_inputs"]["vde"]["synth"].remove("pdk_version")
    assert _files_unlisted("vde", "synth", ws, rec.reads, short) == [name]


def test_only_the_gate_that_writes_a_directory_may_read_its_last_run(
        tmp_path, imap):
    last = ["top/harden/runs/run/final/pnl/a.pnl.v"]
    assert "top_pnl" not in imap["gate_inputs"]["msde"]["top_harden"]
    assert "top_pnl" not in imap["gate_inputs"]["msde"]["top_drc"]
    assert _files_unlisted("msde", "top_harden", tmp_path, last, imap) == []
    assert _files_unlisted("msde", "top_drc", tmp_path, last, imap) == last


@pytest.mark.parametrize("kind", ["harden_config", "harden_info",
                                  "harden_override", "harden_sdc"])
def test_an_input_in_the_gates_own_output_directory_needs_its_kind(
        kind, tmp_path, imap):
    """harden writes harden/, but these files in it are what it runs from."""
    path = [imap["artifact_kinds"][kind]["path"]]
    short = copy.deepcopy(imap)
    row = short["gate_inputs"]["vde"]["harden"]
    assert kind in row
    assert _files_unlisted("vde", "harden", tmp_path, path, imap) == []
    row.remove(kind)
    assert _files_unlisted("vde", "harden", tmp_path, path, short) == path


def test_harden_own_does_not_hold_the_runs(tmp_path, imap):
    short = copy.deepcopy(imap)
    short["gate_inputs"]["msde"]["release"].remove("top_gds")
    gds = "top/harden/runs/run/final/gds/a.gds"
    assert _files_unlisted("msde", "release", tmp_path,
                           ["top/harden/info.yaml", gds], short) == [gds]


def _needed(entry: tuple, runs: list[tuple], imap, monkeypatch) -> bool:
    """True if one of the runs has a finding without this ALLOWED entry."""
    with monkeypatch.context() as m:
        m.setattr(gatereads, "ALLOWED",
                  [e for e in gatereads.ALLOWED if e != entry])
        return any(gatereads.unlisted(skill, gate, ws, reads, imap)
                   for skill, gate, ws, reads in runs
                   if entry[0] in ("*", skill) and entry[1] in ("*", gate))


SYNTH_ENTRY = ("vde", "synth", "spec/spec.md")


def test_every_allowed_read_is_still_made(release_reads, imap, monkeypatch):
    runs = [(skill, "release", ws, reads)
            for skill, (ws, reads) in release_reads.items()]
    ws = release_reads["msde"][0]
    # the three gates' own readers of a nested state.json, without the gate
    for gate, read in {
            "boundary": lambda: check_macro_lib.schematic_of(ws / "analog"),
            "macro_lib": lambda: check_macro_lib.schematic_of(ws / "analog"),
            "top_harden": lambda: [
                check_top_harden.nested(ws, "digital", "vde"),
                check_top_harden.nested(ws, "analog", "ade")]}.items():
        with gatereads.Recorder(ws) as rec:
            read()
        runs.append(("msde", gate, ws, rec.reads))
    # the harden gates' reader of the run before, which no corpus rung has
    for skill, gate in (("vde", "harden"), ("msde", "top_harden")):
        ws = release_reads[skill][0]
        record = ws / "reports" / "recorded" / f"gate-{gate}.json"
        assert record.is_file()
        with gatereads.Recorder(ws) as rec:
            check_harden.recorded_run(record)
        runs.append((skill, gate, ws, rec.reads))
        assert gatereads.unlisted(skill, gate, ws, rec.reads, imap) == []
        other = {"reports/recorded/gate-lint.json": "opened"}
        assert gatereads.unlisted(skill, gate, ws, other, imap)
    stale = [e[:3] for e in gatereads.ALLOWED if e[:3] != SYNTH_ENTRY
             and not _needed(e, runs, imap, monkeypatch)]
    assert not stale, f"no run needs these, drop them from ALLOWED: {stale}"


@pytest.mark.slow
def test_synth_still_reads_the_spec_text(tmp_path, gates, imap, monkeypatch):
    ws = faults.make_scratch_workspace(tmp_path, CORPUS / "vde" / "uart",
                                       "vde", "uart")
    with gatereads.Recorder(ws) as rec:
        _report, result = faults.run_gate(ws, "synth", gates, "vde")
    assert result["status"] == "pass", result.get("failing")
    runs = [("vde", "synth", ws, rec.reads)]
    entry = next(e for e in gatereads.ALLOWED if e[:3] == SYNTH_ENTRY)
    assert _needed(entry, runs, imap, monkeypatch)
    assert gatereads.unlisted("vde", "synth", ws, rec.reads, imap) == []
