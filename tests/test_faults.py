"""engine/scripts/faults.py: manifest loading, scratch workspace assembly,
plant-script import and expect-matching (docs/design.md section 3, "###
M2."). Fast/hermetic pieces only - the real corpus end-to-end run (every
gate, including the slow mcy-driven mutate gate, twice per rung) is the
slow tests/test_corpus_faults.py (and tests/smoke-faults.sh, by hand, for
vde), not part of this suite."""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
SCRIPTS = ENGINE / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))

import pytest  # noqa: E402

import faults  # noqa: E402
from checklib import CheckError  # noqa: E402

MANIFEST = """\
version: 1
faults:
  - name: a_fault
    gate: lint
    plant: plant_a.py
    expect: {status: fail, kind: LATCH}
"""


def make_rung(tmp_path: Path, manifest_text: str | None = None) -> Path:
    rung = tmp_path / "corpus" / "vde" / "widget"
    (rung / "rtl").mkdir(parents=True)
    (rung / "tb").mkdir(parents=True)
    (rung / "faults").mkdir(parents=True)
    (rung / "spec.md").write_text("# widget\n", encoding="utf-8")
    (rung / "spec.yaml").write_text("top: widget\nrequirements: []\n",
                                    encoding="utf-8")
    (rung / "rtl" / "widget.v").write_text("module widget; endmodule\n",
                                           encoding="utf-8")
    (rung / "tb" / "test_widget.py").write_text("# a test module\n",
                                                encoding="utf-8")
    if manifest_text is not None:
        (rung / "faults" / "manifest.yaml").write_text(manifest_text,
                                                        encoding="utf-8")
    return rung


def test_load_manifest_missing_file_raises(tmp_path):
    rung = make_rung(tmp_path)
    with pytest.raises(CheckError):
        faults.load_manifest(rung)


def test_load_manifest_empty_list_raises(tmp_path):
    rung = make_rung(tmp_path, "version: 1\nfaults: []\n")
    with pytest.raises(CheckError):
        faults.load_manifest(rung)


def test_load_manifest_reads_real_entries(tmp_path):
    rung = make_rung(tmp_path, MANIFEST)
    data = faults.load_manifest(rung)
    assert data["faults"][0]["gate"] == "lint"


def test_make_scratch_workspace_nests_flat_spec_under_spec_dir(tmp_path):
    rung = make_rung(tmp_path, MANIFEST)
    tmp_root = tmp_path / "scratch"
    tmp_root.mkdir()
    ws = faults.make_scratch_workspace(tmp_root, rung, "vde", "widget")
    assert (ws / "spec" / "spec.md").is_file()
    assert (ws / "spec" / "spec.yaml").is_file()
    assert (ws / "rtl" / "widget.v").is_file()
    assert (ws / "tb" / "test_widget.py").is_file()
    assert (ws / "state.json").is_file()


def test_make_scratch_workspace_is_a_fresh_copy_each_time(tmp_path):
    rung = make_rung(tmp_path, MANIFEST)
    tmp_root = tmp_path / "scratch"
    tmp_root.mkdir()
    ws1 = faults.make_scratch_workspace(tmp_root, rung, "vde", "widget")
    (ws1 / "rtl" / "widget.v").write_text("mutated", encoding="utf-8")
    ws2 = faults.make_scratch_workspace(tmp_root, rung, "vde", "widget")
    assert ws2 == ws1
    assert (ws2 / "rtl" / "widget.v").read_text(encoding="utf-8") != "mutated"


def test_check_expect_matches():
    result = {"status": "fail", "failing": [{"kind": "LATCH"}, {"kind": "X"}]}
    assert faults.check_expect(
        "f", result, {"status": "fail", "kind": "LATCH"}) == []


def test_check_expect_reports_status_mismatch():
    result = {"status": "pass", "failing": []}
    problems = faults.check_expect("f", result, {"status": "fail"})
    assert len(problems) == 1
    assert "expected gate status" in problems[0]


def test_check_expect_reports_kind_mismatch():
    result = {"status": "fail", "failing": [{"kind": "OTHER"}]}
    problems = faults.check_expect(
        "f", result, {"status": "fail", "kind": "LATCH"})
    assert len(problems) == 1
    assert "kind" in problems[0]


def test_import_plant_missing_script_raises(tmp_path):
    rung = make_rung(tmp_path, MANIFEST)
    with pytest.raises(CheckError):
        faults.import_plant(rung, "nope.py")


def test_import_plant_no_plant_function_raises(tmp_path):
    rung = make_rung(tmp_path, MANIFEST)
    (rung / "faults" / "bad.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(CheckError):
        faults.import_plant(rung, "bad.py")


def test_import_plant_calls_the_real_function(tmp_path):
    rung = make_rung(tmp_path, MANIFEST)
    (rung / "faults" / "good.py").write_text(
        "def plant(ws):\n    (ws / 'marker.txt').write_text('planted')\n",
        encoding="utf-8")
    plant = faults.import_plant(rung, "good.py")
    plant(tmp_path)
    assert (tmp_path / "marker.txt").read_text() == "planted"


HOLDOUT_MANIFEST = """\
version: 1
faults:
  - name: h
    gate: holdout
    plant: plant_h.py
    expect: {status: fail, kind: holdout_failed}
"""


def make_holdout_rung(tmp_path: Path) -> Path:
    rung = make_rung(tmp_path, HOLDOUT_MANIFEST)
    (rung / "holdout").mkdir()
    (rung / "holdout" / "test_widget_holdout.py").write_text(
        "# a holdout module\n", encoding="utf-8")
    (rung / "faults" / "plant_h.py").write_text(
        "def plant(ws):\n    pass\n", encoding="utf-8")
    return rung


def test_run_rung_flags_a_holdout_fault_that_also_breaks_sim(tmp_path, monkeypatch):
    # a holdout fault must be invisible to tb/ - that is the whole point of
    # the gate (gates.yaml: "... which the visible tests do not look"). One
    # that also fails sim demonstrates the wrong thing and must be flagged,
    # even though its own `expect` (holdout/holdout_failed) is satisfied.
    rung = make_holdout_rung(tmp_path)
    calls: list[str] = []

    def fake_run_gate(ws, gate_name, gates, skill, alone=False):
        calls.append(gate_name)
        if gate_name == "holdout" and calls.count("holdout") == 1:
            return {}, {"status": "pass", "failing": []}   # clean reference
        if gate_name == "holdout":
            return {}, {"status": "fail",
                       "failing": [{"kind": "holdout_failed"}]}
        assert gate_name == "sim"
        return {}, {"status": "fail", "failing": [{"kind": "test_failed"}]}

    monkeypatch.setattr(faults, "run_gate", fake_run_gate)
    tmp_root = tmp_path / "scratch"
    tmp_root.mkdir()
    result = faults.run_rung(tmp_root, rung, "vde", gates={})
    assert calls == ["holdout", "holdout", "sim"]
    assert any("must leave the sim gate passing" in p for p in result["problems"])


def test_run_rung_does_not_flag_a_holdout_fault_that_leaves_sim_passing(
        tmp_path, monkeypatch):
    rung = make_holdout_rung(tmp_path)
    calls: list[str] = []

    def fake_run_gate(ws, gate_name, gates, skill, alone=False):
        calls.append(gate_name)
        if gate_name == "holdout" and calls.count("holdout") == 1:
            return {}, {"status": "pass", "failing": []}
        if gate_name == "holdout":
            return {}, {"status": "fail",
                       "failing": [{"kind": "holdout_failed"}]}
        assert gate_name == "sim"
        return {}, {"status": "pass", "failing": []}

    monkeypatch.setattr(faults, "run_gate", fake_run_gate)
    tmp_root = tmp_path / "scratch"
    tmp_root.mkdir()
    result = faults.run_rung(tmp_root, rung, "vde", gates={})
    assert calls == ["holdout", "holdout", "sim"]
    assert result["problems"] == []


def test_run_rung_does_not_check_sim_for_a_non_holdout_fault(tmp_path, monkeypatch):
    rung = make_rung(tmp_path, MANIFEST)   # MANIFEST's own fault is a `lint` gate
    (rung / "faults" / "plant_a.py").write_text(
        "def plant(ws):\n    pass\n", encoding="utf-8")
    calls: list[str] = []

    def fake_run_gate(ws, gate_name, gates, skill, alone=False):
        calls.append(gate_name)
        return {}, {"status": "fail", "failing": [{"kind": "LATCH"}]}

    monkeypatch.setattr(faults, "run_gate", fake_run_gate)
    tmp_root = tmp_path / "scratch"
    tmp_root.mkdir()
    faults.run_rung(tmp_root, rung, "vde", gates={})
    assert "sim" not in calls


def test_run_rung_restores_env_a_plant_sets(tmp_path, monkeypatch):
    rung = make_rung(tmp_path, MANIFEST)
    (rung / "faults" / "plant_a.py").write_text(
        "import os\n"
        "def plant(ws):\n    os.environ['CHIP_FLOW_TEST_PLANT_ENV'] = 'x'\n",
        encoding="utf-8")
    seen: list = []

    def fake_run_gate(ws, gate_name, gates, skill, alone=False):
        seen.append(os.environ.get("CHIP_FLOW_TEST_PLANT_ENV"))
        return {}, {"status": "fail", "failing": [{"kind": "LATCH"}]}

    monkeypatch.delenv("CHIP_FLOW_TEST_PLANT_ENV", raising=False)
    monkeypatch.setattr(faults, "run_gate", fake_run_gate)
    tmp_root = tmp_path / "scratch"
    tmp_root.mkdir()
    faults.run_rung(tmp_root, rung, "vde", gates={})
    assert seen[-1] == "x"   # the gate right after the plant still sees it
    assert "CHIP_FLOW_TEST_PLANT_ENV" not in os.environ


RELEASE_MANIFEST = """\
version: 1
faults:
  - name: r
    gate: release
    plant: plant_r.py
    expect: {status: fail, kind: gate_not_ready}
"""


def make_release_rung(tmp_path: Path) -> Path:
    rung = make_rung(tmp_path, RELEASE_MANIFEST)
    (rung / "faults" / "plant_r.py").write_text(
        "def plant(ws):\n    pass\n", encoding="utf-8")
    return rung


def test_run_rung_excludes_release_from_the_untouched_reference_precheck(
        tmp_path, monkeypatch):
    # release can never "pass" on a bare scratch copy (every OTHER gate has
    # nothing recorded there either) - only the fault's own plant script
    # fabricates that story (a full pipeline pass, recorded, then gone
    # stale). Without the exclusion this generic precheck would call
    # run_gate on the untouched clean_ws too and always report a problem,
    # regardless of what the fault's own plant/expect said.
    rung = make_release_rung(tmp_path)
    calls: list[str] = []

    def fake_run_gate(ws, gate_name, gates, skill, alone=False):
        calls.append(gate_name)
        assert gate_name == "release"
        return {}, {"status": "fail", "failing": [{"kind": "gate_not_ready"}]}

    monkeypatch.setattr(faults, "run_gate", fake_run_gate)
    tmp_root = tmp_path / "scratch"
    tmp_root.mkdir()
    result = faults.run_rung(tmp_root, rung, "vde", gates={})
    assert calls == ["release"]   # never called a second time for a precheck
    assert result["problems"] == []


REFUSAL_MANIFEST = """\
version: 1
faults:
  - name: r
    gate: lint
    plant: plant_a.py
    expect: {status: refused, error: "names the pad"}
"""


def _refusal_run(tmp_path, monkeypatch, outcome):
    rung = make_rung(tmp_path, REFUSAL_MANIFEST)
    (rung / "faults" / "plant_a.py").write_text(
        "def plant(ws):\n    pass\n", encoding="utf-8")
    calls: list[str] = []

    def fake_run_gate(ws, gate_name, gates, skill, alone=False):
        calls.append(gate_name)
        if len(calls) == 1:
            return {}, {"status": "pass", "failing": []}   # clean reference
        if isinstance(outcome, Exception):
            raise outcome
        return {}, outcome

    monkeypatch.setattr(faults, "run_gate", fake_run_gate)
    tmp_root = tmp_path / "scratch"
    tmp_root.mkdir()
    return faults.run_rung(tmp_root, rung, "vde", gates={})["problems"]


def test_a_refusal_fault_is_caught_when_the_gate_refuses_with_its_text(
        tmp_path, monkeypatch):
    assert _refusal_run(tmp_path, monkeypatch,
                        CheckError("the SDC names the pad bit")) == []


def test_a_refusal_fault_that_runs_to_a_verdict_is_a_mismatch(
        tmp_path, monkeypatch):
    # a gate that ran on what it should have refused, pass or fail
    for verdict in ("pass", "fail"):
        problems = _refusal_run(tmp_path / verdict, monkeypatch,
                                {"status": verdict, "failing": []})
        assert len(problems) == 1 and "expected a refusal" in problems[0]


def test_a_refusal_with_other_text_is_a_mismatch(tmp_path, monkeypatch):
    problems = _refusal_run(tmp_path, monkeypatch,
                            RuntimeError("check_lint report status is error: "
                                         "no toolchain"))
    assert len(problems) == 1 and "no toolchain" in problems[0]


def test_a_refusal_expectation_needs_its_text():
    problems = faults.check_refusal("f", lambda: ({}, {"status": "pass"}),
                                    {"status": "refused"})
    assert problems and "needs the 'error'" in problems[0]
