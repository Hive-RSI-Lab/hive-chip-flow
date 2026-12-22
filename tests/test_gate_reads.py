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
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CORPUS = REPO / "corpus"
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))

import check_top_harden  # noqa: E402
import faults  # noqa: E402
import gate as gate_mod  # noqa: E402
import gatereads  # noqa: E402
import statelib  # noqa: E402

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


@pytest.fixture(scope="module")
def release_reads(tmp_path_factory, gates) -> dict:
    """{skill: (workspace, reads)} of release on each committed block. It
    fails there (the harden runs are not tracked), after it has read the
    spec, the reports and the records it judges."""
    out = {}
    for skill, block in RELEASED.items():
        ws = _committed(block, tmp_path_factory.mktemp(skill))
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


def test_a_row_without_the_spec_fails_release(release_reads, imap):
    """The row #400 found short: vde release without spec_yaml."""
    ws, reads = release_reads["vde"]
    short = copy.deepcopy(imap)
    short["gate_inputs"]["vde"]["release"].remove("spec_yaml")
    found = gatereads.unlisted("vde", "release", ws, reads, short)
    assert [v["file"] for v in found] == ["spec/spec.yaml"]


READS = {
    "opened": "open(ws / 'spec/extra.yaml').read()",
    "pathlib": "(ws / 'spec' / 'extra.yaml').read_text()",
    "relative": "os.chdir(ws); open('spec/extra.yaml').read()",
    "tool": "subprocess.run(['cat', 'spec/extra.yaml'], cwd=ws, "
            "stdout=subprocess.DEVNULL, check=True)",
    "tool option": "subprocess.run(['true', '--cfg=' + str(ws / "
                   "'spec/extra.yaml')], check=True)",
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

    def run_gate(ws, gate_name, gates, skill):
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
    with gatereads.Recorder(ws) as rec:  # top_harden's own read, no harden
        check_top_harden.nested(ws, "digital", "vde")
    runs.append(("msde", "top_harden", ws, rec.reads))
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
