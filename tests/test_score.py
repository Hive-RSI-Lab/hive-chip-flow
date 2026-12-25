"""bin/score.py: a known block scores the share of its gate steps that a
run on what they read now passed (the step cache, else the committed seed)
and that carry no workaround; bin/check_all.py fills the cache."""
from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))

import score  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _cache(tmp_path, monkeypatch):
    """Every test its own step cache: never the user's."""
    monkeypatch.setenv("CHIP_FLOW_CACHE", str(tmp_path / "cache"))


def _block(tmp_path: Path, gates: dict, steps: dict | None, skill: str = "x") -> score.Block:
    """Skill `x` registers no gate in gates.yaml: its steps are what it records."""
    d = tmp_path / "b"
    d.mkdir()
    (d / "state.json").write_text(json.dumps({"skill": skill, "block": "b", "gates": gates}))
    if steps is not None:
        (d / score.RECORD).write_text(json.dumps({"ran": "t", "toolchain": "x", "steps": steps}))
    return score.read_blocks(tmp_path)[0]


def test_known_blocks_are_pinned():
    known = score.read_known(score.KNOWN)
    assert {k["name"] for k in known} >= {"r2r_dac", "counter"}


def _now(monkeypatch):
    monkeypatch.setattr(score, "sources", lambda b: "now")
    monkeypatch.setattr(score, "step_sources", lambda b, steps: {s: "h-" + s for s in steps})


def test_no_run_scores_zero(tmp_path, monkeypatch):
    _now(monkeypatch)
    b = _block(tmp_path, {"lint": {"status": "pass"}}, None)
    share, line = score.block_share(b, {})
    assert share == 0 and "top/lint (not run on these inputs)" in line


def test_a_record_from_other_sources_scores_zero(tmp_path, monkeypatch):
    _now(monkeypatch)
    b = _block(tmp_path, {"lint": {"status": "pass"}}, {"top/lint": "pass"})
    share, line = score.block_share(b, {})
    assert share == 0 and "not run on these inputs" in line


def test_a_cached_run_on_these_inputs_counts_with_no_record(tmp_path, monkeypatch):
    _now(monkeypatch)
    b = _block(tmp_path, {"lint": {}, "sim": {}}, None)
    score.cache_put("b", "top/lint", "h-top/lint", "pass", 3, "tree")
    score.cache_put("b", "top/sim", "other inputs", "pass", 3, "tree")
    share, line = score.block_share(b, {})
    assert share == 0.5 and "top/sim (not run on these inputs)" in line
    score.cache_put("b", "top/sim", "h-top/sim", "fail", 3, "tree")
    share, line = score.block_share(b, {})
    assert share == 0.5 and "top/sim (fail)" in line


def test_the_cache_wins_over_the_seed(tmp_path, monkeypatch):
    _now(monkeypatch)
    b = _block(tmp_path, {"lint": {}}, {"top/lint": "fail"})
    rec = json.loads((b.path / score.RECORD).read_text())
    (b.path / score.RECORD).write_text(json.dumps({**rec, "step_sources": {"top/lint": "h-top/lint"}}))
    assert score.block_share(b, {})[0] == 0
    score.cache_put("b", "top/lint", "h-top/lint", "pass", 3, "tree")
    assert score.block_share(b, {})[0] == 1


def test_a_waived_gate_is_a_step_in_pipeline_order(tmp_path):
    b = _block(tmp_path, {"release": {}, "lint": {}}, None, skill="vde")
    (b.path / "reports").mkdir()
    (b.path / "reports" / "waivers.json").write_text(json.dumps([{"gate": "timing"}]))
    steps = [(g, waived) for _, g, waived in score.plan(b)]
    gates = [g for g, _ in steps]
    assert gates.index("lint") < gates.index("timing") < gates.index("release")
    assert [g for g, waived in steps if waived] == ["timing"]


def _rows(skill: str) -> list[str]:
    return [g for g, _, _ in score.gate_rows(ROOT / "engine" / "reference" / "gates.yaml")[skill]]


def test_a_gate_with_no_record_is_owed_not_skipped(tmp_path, monkeypatch):
    _now(monkeypatch)
    b = _block(tmp_path, {"lint": {"status": "pass"}}, {"top/lint": "pass"}, skill="vde")
    (b.path / score.RECORD).write_text(json.dumps(
        {"steps": {"top/lint": "pass"}, "step_sources": {"top/lint": "h-top/lint"}}))
    assert [g for _, g, _ in score.plan(b)] == _rows("vde")
    assert score.owed(b) == {f"top/{g}" for g in _rows("vde")} - {"top/lint"}
    got = score.outcomes(b)
    assert got.pop("top/lint") == "pass" and set(got.values()) == {None}
    share, line = score.block_share(b, {})
    assert share == 1 / len(_rows("vde"))
    assert "top/lec (owed: no record)" in line


def test_an_owed_gate_a_run_covers_counts(tmp_path, monkeypatch):
    _now(monkeypatch)
    b = _block(tmp_path, {}, None, skill="ade")
    for g in _rows("ade"):
        score.cache_put("b", f"top/{g}", f"h-top/{g}", "pass", 1, "tree")
    assert score.block_share(b, {})[0] == 1


def test_a_gate_the_spec_declares_not_applicable_is_not_owed(tmp_path, monkeypatch):
    monkeypatch.setattr(score, "not_applicable", lambda ws, skill, g: g == "mc")
    b = _block(tmp_path, {}, None, skill="ade")
    assert [g for _, g, _ in score.plan(b)] == [g for g in _rows("ade") if g != "mc"]


def test_a_recorded_or_waived_gate_stays_a_step_even_if_not_applicable(tmp_path, monkeypatch):
    monkeypatch.setattr(score, "not_applicable", lambda ws, skill, g: True)
    b = _block(tmp_path, {"mc": {"status": "fail"}}, None, skill="ade")
    (b.path / "reports").mkdir()
    (b.path / "reports" / "waivers.json").write_text(json.dumps([{"gate": "drc"}]))
    assert [(g, waived) for _, g, waived in score.plan(b)] == [("mc", False), ("drc", True)]


def test_a_spec_that_cant_be_read_leaves_the_gate_owed(tmp_path):
    b = _block(tmp_path, {}, None, skill="ade")   # no spec/spec.yaml
    assert "top/mc" in score.owed(b)


def test_an_engine_that_cant_be_imported_leaves_the_gate_owed(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "attest", None)   # import raises ImportError
    assert score.not_applicable(tmp_path, "ade", "mc") is False


def test_tracked_blocks_owe_every_registered_gate_but_declared_ones():
    for b in score.read_blocks(ROOT / "blocks"):
        got = {(w.tag, g) for w, g, _ in score.plan(b)}
        for w in b.workspaces:
            for g in _rows(w.skill):
                na = score.not_applicable(b.path / w.rel, w.skill, g)
                assert (w.tag, g) in got or na, (b.name, w.tag, g)


def test_plan_orders_as_the_engine_does():
    sys.path[:0] = [str(ROOT / "engine" / "scripts"), str(ROOT / "engine" / "lib")]
    import state
    rows = score.gate_rows(ROOT / "engine" / "reference" / "gates.yaml")
    for skill in ("vde", "ade", "msde"):
        assert [g for g, _, _ in rows[skill]] == \
            [g for _, g in state.applicable_gate_order(skill)], skill


def test_share_counts_passed_and_waived_steps_with_no_workaround(tmp_path, monkeypatch):
    _now(monkeypatch)
    steps = {"top/lint": "pass", "top/sim": "waived", "top/synth": "fail", "top/harden": "pass"}
    b = _block(tmp_path, {g.split("/")[1]: {"status": "pass"} for g in steps}, steps)
    (b.path / "reports").mkdir()
    (b.path / "reports" / "waivers.json").write_text(json.dumps([{"gate": "sim"}]))
    rec = json.loads((b.path / score.RECORD).read_text())
    (b.path / score.RECORD).write_text(json.dumps({**rec, "sources": "now"}))
    share, line = score.block_share(b, {})
    assert share == 0.75 and "top/synth (fail)" in line
    shim = score.Workaround("w", "shim", ["b"], ["top/harden"])
    share, line = score.block_share(b, {"w": shim})
    assert share == 0.5 and "top/harden (w)" in line


def test_a_cached_waived_step_counts_only_until_its_waiver_expires(tmp_path, monkeypatch):
    """#540: score counts a cached "waived" as clean only while a waiver
    naming the gate has no expires or one still ahead."""
    _now(monkeypatch)
    b = _block(tmp_path, {"lint": {"status": "pass"}, "sim": {"status": "fail"}}, None)
    (b.path / "reports").mkdir()
    wf = b.path / "reports" / "waivers.json"
    score.cache_put("b", "top/lint", "h-top/lint", "pass", 1, "tree")
    score.cache_put("b", "top/sim", "h-top/sim", "waived", 1, "tree")
    for waivers, clean in (([{"gate": "sim", "expires": "2999-01-01"}], True),
                           ([{"gate": "sim"}], True),
                           ([{"gate": "sim", "expires": "2020-01-01T00:00:00Z"}], False),
                           ([{"gate": "sim", "expires": "never"}], False),
                           ([{"gate": "sim", "expires": "2020-01-01"},
                             {"gate": "sim", "expires": "2999-01-01"}], True),
                           ([{"gate": "lint"}], False)):
        wf.write_text(json.dumps(waivers))
        share, line = score.block_share(b, {})
        assert share == (1 if clean else 0.5), (waivers, line)
        assert clean or "top/sim (waived, but its waiver has expired)" in line


def test_failed_step_stays_a_step(tmp_path):
    b = _block(tmp_path, {"lint": {"status": "fail"}, "sim": {"status": "pass"}}, None)
    assert b.steps() == ["top/lint", "top/sim"]



def _repo(tmp_path: Path, monkeypatch) -> Path:
    """A git tree with a two-gate engine and one vde block: gate.py imports
    checklib; check_sim.py reads reference/sim.yaml and runs helper.py."""
    import subprocess
    files = {
        "bin/eda": "#!/bin/sh\n",
        "engine/lib/checklib.py": "X = 1\n",
        "engine/scripts/gate.py": '"""Runs check_<tool>.py; gates.yaml."""\nimport checklib\n'
                                  'G = "gates.yaml"\n',
        "engine/scripts/check_lint.py": "import checklib\n",
        "engine/scripts/check_sim.py": 'from checklib import X\nY = ("reference", "sim.yaml")\n'
                                       'H = "helper.py"\n',
        "engine/scripts/helper.py": "",
        "engine/scripts/unused.py": "",
        "engine/reference/gates.yaml": "gates:\n  vde:\n    lint:\n      tool: lint\n"
                                       "    sim:\n      tool: sim\n",
        "engine/reference/sim.yaml": "a: 1\n",
        "engine/reference/nobody.json": "{}\n",
        "blocks/b/state.json": json.dumps({"skill": "vde", "block": "b",
                                           "gates": {"lint": {}, "sim": {}}}),
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    monkeypatch.setattr(score, "ROOT", tmp_path)
    return tmp_path


def _stale_after(root: Path, rel: str) -> set[str]:
    b = score.read_blocks(root / "blocks")[0]
    before = score.step_sources(b, ["top/lint", "top/sim"])
    (root / rel).write_text((root / rel).read_text() + "# edit\n")
    after = score.step_sources(b, ["top/lint", "top/sim"])
    return {s for s in before if before[s] != after[s]}


def test_an_engine_file_no_gate_reads_stales_nothing(tmp_path, monkeypatch):
    assert _stale_after(_repo(tmp_path, monkeypatch), "engine/scripts/unused.py") == set()


def test_a_gates_own_script_and_what_it_reads_stale_it(tmp_path, monkeypatch):
    root = _repo(tmp_path, monkeypatch)
    for rel in ("engine/scripts/check_sim.py", "engine/reference/sim.yaml",
                "engine/scripts/helper.py"):
        assert _stale_after(root, rel) == {"top/sim"}, rel


def test_an_earlier_steps_engine_stales_the_steps_after_it(tmp_path, monkeypatch):
    assert _stale_after(_repo(tmp_path, monkeypatch), "engine/scripts/check_lint.py") == \
        {"top/lint", "top/sim"}


def test_gate_its_libraries_the_block_and_unnamed_data_stale_every_step(tmp_path, monkeypatch):
    root = _repo(tmp_path, monkeypatch)
    for rel in ("engine/scripts/gate.py", "engine/lib/checklib.py", "engine/reference/gates.yaml",
                "engine/reference/nobody.json", "bin/eda", "blocks/b/state.json"):
        assert _stale_after(root, rel) == {"top/lint", "top/sim"}, rel


def test_a_step_recorded_stale_is_not_clean(tmp_path, monkeypatch):
    root = _repo(tmp_path, monkeypatch)
    b = score.read_blocks(root / "blocks")[0]
    steps = {"top/lint": "pass", "top/sim": "pass"}
    rec = {"ran": "t", "steps": steps, "step_sources": score.step_sources(b, list(steps))}
    (b.path / score.RECORD).write_text(json.dumps(rec))
    assert score.block_share(b, {})[0] == 1
    with (root / "engine/scripts/check_sim.py").open("a") as f:
        f.write("Z = 2\n")
    share, line = score.block_share(b, {})
    assert share == 0.5 and "top/sim (not run on these inputs)" in line


def _check_all(root: Path, monkeypatch, run_gate, *args: str) -> int:
    import check_all
    monkeypatch.setattr(check_all, "ROOT", root)
    monkeypatch.setattr(check_all, "run_gate", run_gate)
    monkeypatch.setattr(sys, "argv", ["check_all", "--no-probes", *args])
    return check_all.main()


def test_check_all_fills_the_cache_the_score_reads(tmp_path, monkeypatch):
    root = _repo(tmp_path, monkeypatch)
    ran = []

    def gate(ws, skill, g, logs, tag, timeout=None, samples=None):
        ran.append(g)
        return True, "pass"
    assert _check_all(root, monkeypatch, gate) == 0
    b = score.read_blocks(root / "blocks")[0]
    assert ran == ["lint", "sim"] and score.block_share(b, {})[0] == 1
    assert not (b.path / score.RECORD).exists()
    # --stale: everything is covered, so nothing runs
    assert _check_all(root, monkeypatch, gate, "--stale") == 0 and ran == ["lint", "sim"]
    with (root / "engine/scripts/check_sim.py").open("a") as f:
        f.write("Z = 2\n")
    assert _check_all(root, monkeypatch, gate, "--stale") == 0
    assert ran == ["lint", "sim", "lint", "sim"] and score.block_share(b, {})[0] == 1


def test_check_all_prints_a_harden_regression_against_the_record(
        tmp_path, monkeypatch, capsys):
    """#152: a harden re-recorded with worse slack shows the regression in
    check-all's output, from the gate result's facts.qor_diff; a first
    harden says "no baseline"."""
    sys.path.insert(0, str(ROOT / "engine" / "lib"))
    import qorlib
    root = _repo(tmp_path, monkeypatch)
    old = qorlib.extract({"timing__setup__ws": 1.0, "design__instance__count": 42})
    new = qorlib.extract({"timing__setup__ws": 0.5, "design__instance__count": 42})
    prev = {"status": "pass", "recorded_ts": "2026-11-01T00:00:00Z",
            "facts": {"qor": old}}
    diffs = {"lint": qorlib.baseline_diff(None, old),
             "sim": qorlib.baseline_diff(prev, new)}

    def gate(ws, skill, g, logs, tag, timeout=None, samples=None):
        (logs / f"{tag}-{g}.json").write_text(json.dumps(
            {"status": "pass", "facts": {"qor_diff": diffs[g]}}))
        return True, "pass"
    assert _check_all(root, monkeypatch, gate) == 0
    out = capsys.readouterr().out
    assert "qor vs recorded: no baseline" in out
    assert ("qor vs recorded of 2026-11-01T00:00:00Z: 1 regression(s): "
            "setup_ws 1.0 -> 0.5") in out


def test_a_step_cut_off_by_the_budget_is_not_clean(tmp_path, monkeypatch):
    import check_all
    root = _repo(tmp_path, monkeypatch)

    def gate(ws, skill, g, logs, tag, timeout=None, samples=None):
        assert timeout is not None and timeout > 0
        assert samples == score.mc_samples("b", tag)
        if g == "sim":
            raise check_all.OutOfTime
        return True, "pass"
    assert _check_all(root, monkeypatch, gate, "--budget", "600", "--record") == 1
    b = score.read_blocks(root / "blocks")[0]
    share, line = score.block_share(b, {})
    assert share == 0.5 and "top/sim (not run on these inputs)" in line
    assert not (b.path / score.RECORD).exists()   # a cut-off run is no seed


def test_check_all_tells_the_gate_where_to_keep_its_samples(tmp_path, monkeypatch):
    # and a step that read samples back costs what they took when they ran
    import check_all
    fake = tmp_path / "eda"
    fake.write_text("#!/bin/sh\n"
                    "while [ $# -gt 0 ]; do [ \"$1\" = --out ] && out=$2; shift; done\n"
                    "echo \"$CHIP_FLOW_MC_SAMPLES\" > \"$out.where\"\n"
                    "echo '{\"status\": \"pass\", \"facts\": {\"reused_cpu_s\": 1000}}' > \"$out\"\n")
    fake.chmod(0o755)
    monkeypatch.setattr(check_all, "EDA", str(fake))
    kept = tmp_path / "cache" / "mc.samples.jsonl"
    ok, why = check_all.run_gate(tmp_path, "s", "mc", tmp_path, "t", None, kept)
    assert ok, why
    assert (tmp_path / "t-mc.json.where").read_text().strip() == str(kept)
    assert check_all.reused_cpu(tmp_path, "t", "mc") == 1000
    assert check_all.reused_cpu(tmp_path, "t", "sim") == 0

    root = _repo(tmp_path / "r", monkeypatch)

    def gate(ws, skill, g, logs, tag, timeout=None, samples=None):
        (logs / f"{tag}-{g}.json").write_text(json.dumps(
            {"facts": {"reused_cpu_s": 1000} if g == "sim" else {}}))
        return True, "pass"
    assert _check_all(root, monkeypatch, gate) == 0
    cpu = sorted(json.loads(p.read_text())["cpu_s"]
                 for p in score.cache_dir().rglob("*.json"))
    assert cpu[0] < 100 and cpu[1] >= 1000


def _waiver_repo(tmp_path, monkeypatch, **waiver):
    """_repo with a waiver on `sim`, and the engine's freshness verdict for
    the scratch copy stubbed to fixed current inputs."""
    sys.path.insert(0, str(ROOT / "engine" / "lib"))
    sys.path.insert(0, str(ROOT / "engine" / "scripts"))
    import attest
    import checklib
    import statelib
    root = _repo(tmp_path, monkeypatch)
    current = {"rtl": "abc"}
    monkeypatch.setattr(statelib, "freshness_report", lambda data, ws, imap: {
        "gates": {"sim": {"fresh": True, "hash_valid": True, "current_inputs": current}}})
    w = {"gate": "sim", "reason": "known", "approved_by": "review",
         "inputs_sha256": attest.waiver_inputs_sha256(current),
         "checker_version": checklib.CHECKER_VERSION, **waiver}
    (root / "blocks/b/reports").mkdir(parents=True)
    (root / "blocks/b/reports/waivers.json").write_text(json.dumps([w]))
    return root


def _sim_fails(ws, skill, g, logs, tag, timeout=None, samples=None):
    return (False, "fail: 1 failing") if g == "sim" else (True, "pass")


@pytest.mark.parametrize("waiver, problem", [
    ({}, None),
    ({"expires": "2999-01-01T00:00:00Z"}, None),
    ({"inputs_sha256": "0" * 64}, "approved against different inputs"),
    ({"expires": "2020-01-01T00:00:00Z"}, "expired 2020-01-01T00:00:00Z"),
])
def test_check_all_waives_a_failing_gate_only_under_a_valid_waiver(
        tmp_path, monkeypatch, capsys, waiver, problem):
    """#540: a failing waived gate is recorded "waived" only when its waiver
    passes release's own check (attest.waiver_problems); otherwise "fail",
    with each problem printed."""
    root = _waiver_repo(tmp_path, monkeypatch, **waiver)
    rc = _check_all(root, monkeypatch, _sim_fails, "--record")
    out = capsys.readouterr().out
    rec = json.loads((root / "blocks/b" / score.RECORD).read_text())
    if problem is None:
        assert rc == 0 and rec["steps"]["top/sim"] == "waived"
        assert "waived top/sim" in out
    else:
        assert rc == 1 and rec["steps"]["top/sim"] == "fail"
        assert "FAIL top/sim" in out and f"waiver [sim]: {problem}" in out


def test_check_all_fails_a_waived_gate_whose_waiver_it_cant_judge(tmp_path, monkeypatch, capsys):
    import statelib
    root = _waiver_repo(tmp_path, monkeypatch)

    def broken(data, ws, imap):
        raise ValueError("no map")
    monkeypatch.setattr(statelib, "freshness_report", broken)
    assert _check_all(root, monkeypatch, _sim_fails, "--record") == 1
    assert "waiver [sim]: could not be judged: ValueError: no map" in capsys.readouterr().out


def test_speed_term_falls_with_cpu_and_needs_times():
    assert score.speed(1.0, None) == 0
    assert score.speed(1.0, 0) == 100
    assert score.speed(1.0, score.SPEED_R) == 50
    assert score.speed(0.5, score.SPEED_R) == 25
    assert score.speed(1.0, 100) > score.speed(1.0, 200)


def test_block_cpu_sums_the_records_step_times(tmp_path, monkeypatch):
    _now(monkeypatch)
    b = _block(tmp_path, {"lint": {"status": "pass"}, "sim": {"status": "pass"}},
               {"top/lint": "pass", "top/sim": "pass"})
    assert score.block_cpu(b) is None
    rec = json.loads((b.path / score.RECORD).read_text())
    rec["step_sources"] = {"top/lint": "h-top/lint", "top/sim": "h-top/sim"}
    rec["step_cpu_s"] = {"top/lint": 1.5}
    (b.path / score.RECORD).write_text(json.dumps(rec))
    assert score.block_cpu(b) is None   # a step with no time: no speed
    rec["step_cpu_s"]["top/sim"] = 2.5
    (b.path / score.RECORD).write_text(json.dumps(rec))
    assert score.block_cpu(b) == 4.0
    # a cached run on what the step reads now wins over the seed's time
    score.cache_put("b", "top/sim", "h-top/sim", "pass", 9, "tree", cpu=7.0)
    assert score.block_cpu(b) == 8.5
    rec["step_sources"]["top/lint"] = "older inputs"
    (b.path / score.RECORD).write_text(json.dumps(rec))
    assert score.block_cpu(b) is None   # a stale seed's time doesn't count


import score_faults  # noqa: E402


def test_every_corpus_manifest_reads():
    rungs = score_faults.read_rungs()
    assert {r.id for r in rungs} >= {"vde/uart", "ade/mirror", "msde/dac_tile"}
    assert all(r.faults for r in rungs)
    assert [r for r in rungs if r.id == "vde/counter8"][0].hardens()


def _rung(tmp_path) -> score_faults.Rung:
    return score_faults.Rung("vde", "toy", tmp_path, [("a", "lint"), ("b", "sim")])


def _report(*msgs, status=None):
    return {"status": status or ("violations" if msgs else "pass"),
            "violations": [{"msg": m} for m in msgs]}


def test_caught_counts_faults_no_problem_names(tmp_path):
    r = _rung(tmp_path)
    assert score_faults.caught(r, _report()) == {"a", "b"}
    assert score_faults.caught(r, _report("toy/b: expected gate status 'fail'")) == {"a"}
    # a failing reference proves no catch, nor does a run that errored
    assert score_faults.caught(r, _report("toy: untouched reference fails gate 'lint'")) == set()
    assert score_faults.caught(r, {"status": "error"}) == set()


def test_fault_share_caches_and_refuses_what_didnt_run(tmp_path, monkeypatch):
    monkeypatch.setenv("CHIP_FLOW_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(score_faults, "fault_sources", lambda r, *a: "k-" + r.name)
    # fault_sources, the engine graph's one reader here, is stubbed: skip
    # building the graph (a parse of every engine module) on each call
    monkeypatch.setattr(score, "Engine", lambda: None)
    r = _rung(tmp_path)
    runs = []

    def runner(rung, timeout):
        runs.append(rung.name)
        return _report("toy/a: missed"), 1.0, ""

    assert score_faults.fault_share([r], budget=0, runner=runner)[:2] == (0, 2)
    assert runs == []
    got, planted, lines = score_faults.fault_share([r], budget=10, runner=runner)
    assert (got, planted, runs) == (1, 2, ["toy"]) and "missed: a" in lines[0]
    # cached: no second run, even with no budget
    assert score_faults.fault_share([r], budget=0, runner=runner)[:2] == (1, 2)
    assert runs == ["toy"]
    # a run that left no report counts nothing and isn't cached
    r2 = score_faults.Rung("vde", "two", tmp_path, [("c", "lint")])
    got, _, lines = score_faults.fault_share(
        [r2], budget=10, runner=lambda rung, t: (None, 5.0, "killed after 1 s"))
    assert got == 0 and "killed" in lines[0]
    assert not (tmp_path / "cache" / "faults" / "k-two.json").exists()


def _fake_chip_flow(tmp_path, monkeypatch, body: str) -> Path:
    """score_faults' chip-flow, faked: starts a long-sleeping second program,
    writes its pid, then runs body ($7 is run_rung's --out)."""
    pidfile = tmp_path / "grandchild.pid"
    sh = tmp_path / "chip-flow"
    sh.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > '{pidfile}'\n{body}\n")
    sh.chmod(0o755)
    monkeypatch.setattr(score_faults, "CHIP_FLOW", sh)
    return pidfile


def _dies(pid: int, within: float = 5.0) -> bool:
    """pid is gone, or a zombie nothing has reaped yet."""
    end = time.monotonic() + within
    while time.monotonic() < end:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return True
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("body,timeout,want,why", [
    ("sleep 300", 2.0, None, "killed after 2 s"),
    # output cut in the middle of a character by the kill
    ("printf '\\303'; sleep 300", 2.0, None, "killed after 2 s"),
    ("""echo '{"status": "pass"}' > "$7\"""", 20.0, {"status": "pass"}, ""),
    ("echo no such rung >&2; exit 2", 20.0, None, "no report (exit 2): no such rung"),
], ids=["timeout", "cut-output", "report", "no-report"])
def test_run_rung_leaves_no_tool_running(tmp_path, monkeypatch, body, timeout, want, why):
    """The time limit used to kill only chip-flow itself: a simulator it had
    started ran on, writing to a scratch folder already deleted."""
    pidfile = _fake_chip_flow(tmp_path, monkeypatch, body)
    out, dt, got_why = score_faults.run_rung(_rung(tmp_path), timeout)
    pid = int(pidfile.read_text())
    try:
        assert (out, got_why) == (want, why)
        assert dt < 15
        assert _dies(pid), f"{pid}, started by the rung, outlived it"
    finally:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_what_a_module_names_follows_its_source():
    """_names_in is kept by content: imports, scripts and path parts, no
    docstrings, and an edited module is read again (#761)."""
    src = b'"""not_me.py"""\nimport yamlio, a.b\nfrom c.d import e\nx = "scripts/run_me.py"\n'
    mods, parts = score._names_in(src)
    assert mods == {"yamlio", "a", "c", "run_me"}
    assert parts == {"scripts", "run_me.py"}
    assert score._names_in(src + b"import later\n")[0] == mods | {"later"}
    assert score._names_in(b"def (:\n") is None


def test_fault_sources_moves_with_the_rung(tmp_path):
    r = [x for x in score_faults.read_rungs() if x.id == "vde/spi_fifo"][0]
    eng = score.Engine()   # one engine graph for the first two keys
    a = score_faults.fault_sources(r, eng)
    other = [x for x in score_faults.read_rungs() if x.id == "vde/uart"][0]
    assert a != score_faults.fault_sources(other, eng)
    # a fresh graph keys the rung the same
    assert a == score_faults.fault_sources(r)
