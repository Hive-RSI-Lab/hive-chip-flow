"""engine/scripts/sim_run.py: ngspice bench running at one or more PVT
corners (docs/design.md 1.3, 1.5, "### M8."). Fast tests fake `eda` itself
(a tiny script printing canned ngspice-shaped text) so corner/sizing
plumbing is exercised with no real ngspice call; `slow` tests run the REAL
gf180mcuD toolchain end to end - see test_check_sim_tt.py /
test_check_sim_pvt.py for the gate-level real-tool proofs this milestone's
brief asks for ("prove with a test that an ngspice run that errors, fails
to converge, or produces a measure it never printed fails the gate")."""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
SCRIPTS = ENGINE / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))

import pytest  # noqa: E402

import sim_run  # noqa: E402
from checklib import CheckError  # noqa: E402

SPEC_YAML = """\
top: widget
supply: {vdd: 3.3}
devices: [xm1]
requirements: []
measures:
  - {name: vout, bounds: {min: 1.0, max: 1.5}, corners: default}
"""

BENCH_TEMPLATE = """\
.include '{{PDK}}/libs.tech/ngspice/design.spice'
.lib '{{PDK}}/libs.tech/ngspice/sm141064.spice' {{CORNER}}
.temp {{TEMP_C}}
.include '{{NETLIST}}'
{{SIZING}}
vdd vdd 0 {{VDD}}
.control
op
print v(vdd)
.endc
.end
"""

BOUNDS = json.dumps([{"measure": "vout", "min": 1.0, "max": 1.5}])


def make_ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    for sub in ("spec", "netlist", "tb", "sizing"):
        (ws / sub).mkdir(parents=True)
    (ws / "spec" / "spec.yaml").write_text(SPEC_YAML, encoding="utf-8")
    (ws / "netlist" / "widget.cir").write_text("* netlist\n", encoding="utf-8")
    (ws / "tb" / "widget_tb.cir").write_text(BENCH_TEMPLATE, encoding="utf-8")
    (ws / "tb" / "widget_tb.bounds.json").write_text(BOUNDS, encoding="utf-8")
    return ws


def make_fake_eda(tmp_path: Path, stdout: str, stderr: str = "",
                  exit_code: int = 0) -> Path:
    """A stand-in for bin/eda that ignores its arguments (including
    `--print-toolchain-root`, answered with a fake toolchain dir so
    pdk_root() resolves) and prints canned text - proves sim_run's own
    plumbing (deck materialization, corner/sizing substitution, bounds
    scoring) independent of a real ngspice call."""
    fake_root = tmp_path / "fake_toolchain"
    (fake_root / "foss" / "pdks" / "gf180mcuD").mkdir(parents=True)
    script = tmp_path / "fake_eda"
    script.write_text(
        "#!/usr/bin/env bash\n"
        "if [ \"$1\" = --print-toolchain-root ]; then\n"
        f"  echo '{fake_root}'\n"
        "  exit 0\n"
        "fi\n"
        f"cat >&2 <<'STDERR'\n{stderr}\nSTDERR\n"
        f"cat <<'STDOUT'\n{stdout}\nSTDOUT\n"
        f"exit {exit_code}\n",
        encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


CLEAN_MEASURE_STDOUT = """\

  Measurements for Transient Analysis

vout                 =  1.20000e+00
"""


def test_run_workspace_benches_clean_pass(tmp_path):
    ws = make_ws(tmp_path)
    eda = make_fake_eda(tmp_path, CLEAN_MEASURE_STDOUT)
    result = sim_run.run_workspace_benches(ws, eda_bin=eda, corner_names=["tt"])
    assert result["violations"] == []
    assert result["results"][0]["measures"]["vout"] == pytest.approx(1.2)


def test_run_workspace_benches_out_of_bounds_fails(tmp_path):
    ws = make_ws(tmp_path)
    bad_stdout = CLEAN_MEASURE_STDOUT.replace("1.20000e+00", "9.90000e+00")
    eda = make_fake_eda(tmp_path, bad_stdout)
    result = sim_run.run_workspace_benches(ws, eda_bin=eda, corner_names=["tt"])
    kinds = {v["kind"] for v in result["violations"]}
    assert "sim_bound_fail" in kinds


def test_run_workspace_benches_never_printed_measure_fails(tmp_path):
    ws = make_ws(tmp_path)
    eda = make_fake_eda(tmp_path, "\n  Measurements for Transient Analysis\n")
    result = sim_run.run_workspace_benches(ws, eda_bin=eda, corner_names=["tt"])
    kinds = {v["kind"] for v in result["violations"]}
    assert "sim_measure_missing" in kinds


def test_run_workspace_benches_engine_error_fails_even_with_clean_measures(tmp_path):
    # the exact case this milestone's brief calls out: a run that "fails to
    # converge" but still prints every requested measure must still fail.
    ws = make_ws(tmp_path)
    eda = make_fake_eda(tmp_path, CLEAN_MEASURE_STDOUT,
                        stderr="Warning: singular matrix:  check node x\n")
    result = sim_run.run_workspace_benches(ws, eda_bin=eda, corner_names=["tt"])
    kinds = {v["kind"] for v in result["violations"]}
    assert "sim_engine_error_singular_matrix" in kinds


def _capture_ngspice(monkeypatch, stdout, stderr="", rc=0):
    """Stand in for ngspice itself and record the timeout each run got."""
    seen = []

    def fake(eda_bin, deck_path, cwd, timeout):
        seen.append(timeout)
        return stdout, stderr, rc
    monkeypatch.setattr(sim_run.simlib, "run_ngspice", fake)
    monkeypatch.setattr(sim_run, "toolchain_root", lambda *a, **k: Path("/nonexistent-toolchain"))
    return seen


def test_timeout_is_a_finding_even_when_every_measure_printed(tmp_path, monkeypatch):
    # sim_run's timeout must stay a refusal, never a pass: this run printed
    # vout inside its bound and was then cut off.
    ws = make_ws(tmp_path)
    _capture_ngspice(monkeypatch, CLEAN_MEASURE_STDOUT,
                     "\n[sim_run] timed out after 60s", -1)
    result = sim_run.run_workspace_benches(ws, corner_names=["tt"])
    kinds = {v["kind"] for v in result["violations"]}
    assert kinds == {"sim_engine_error_sim_timeout"}


def test_bench_can_ask_for_a_longer_timeout(tmp_path, monkeypatch):
    # a 256-code DAC bench on a loaded host needs more than 60 s per corner
    ws = make_ws(tmp_path)
    seen = _capture_ngspice(monkeypatch, CLEAN_MEASURE_STDOUT)
    sim_run.run_workspace_benches(ws, corner_names=["tt"])
    assert seen == [60.0]  # no directive: the caller's default holds

    bench = ws / "tb" / "widget_tb.cir"
    bench.write_text("* sim_timeout_s: 600\n" + BENCH_TEMPLATE, encoding="utf-8")
    seen.clear()
    result = sim_run.run_workspace_benches(ws, corner_names=["tt"], timeout=30)
    assert seen == [600.0]
    assert result["violations"] == []

    seen.clear()
    sim_run.run_workspace_benches(ws, corner_names=["tt"], timeout=900)
    assert seen == [900.0]  # a bench never shortens the caller's limit



def test_a_step_coarser_than_the_fastest_edge_is_a_warning(tmp_path, monkeypatch):
    # the comparator's default step read its tail-current peak 10% high
    # (docs/xsim.md): a bench whose tran max step exceeds its fastest
    # source edge / 25 is named, as a warning, and the run still scores
    ws = make_ws(tmp_path)
    _capture_ngspice(monkeypatch, CLEAN_MEASURE_STDOUT)
    bench = ws / "tb" / "widget_tb.cir"
    coarse = BENCH_TEMPLATE.replace(
        "op\n", "tran 10p 20n\n").replace(
        "vdd vdd 0 {{VDD}}\n",
        "vdd vdd 0 {{VDD}}\nvclk clk 0 pulse(0 3.3 1n 50p 50p 1n 2n)\n")
    bench.write_text(coarse, encoding="utf-8")
    result = sim_run.run_workspace_benches(ws, corner_names=["tt"])
    found = [v for v in result["violations"] if v["kind"] == "tran_step_coarse"]
    assert len(found) == 1 and found[0]["severity"] == "warning"
    assert {v["severity"] for v in result["violations"]} == {"warning"}

    bench.write_text(coarse.replace("tran 10p 20n", "tran 10p 20n 0 2p"),
                     encoding="utf-8")
    result = sim_run.run_workspace_benches(ws, corner_names=["tt"])
    assert result["violations"] == []


def test_simulate_false_reads_the_benches_and_runs_nothing(tmp_path):
    ws = make_ws(tmp_path)
    bench = ws / "tb" / "widget_tb.cir"
    bench.write_text(BENCH_TEMPLATE.replace("op\n", "tran 1n 100n\n").replace(
        "vdd vdd 0 {{VDD}}\n",
        "vdd vdd 0 {{VDD}}\nvclk clk 0 pulse(0 3.3 1n 50p 50p 1n 2n)\n"),
        encoding="utf-8")
    # an out-of-bounds measure too, which only the real run can report
    eda = make_fake_eda(tmp_path, CLEAN_MEASURE_STDOUT.replace(
        "1.20000e+00", "9.90000e+00"))
    real = sim_run.run_workspace_benches(ws, eda_bin=eda, corner_names=["tt"])
    (ws / "log" / "sim" / "marker").write_text("kept", encoding="utf-8")
    read = sim_run.run_workspace_benches(ws, eda_bin=eda, corner_names=["tt"],
                                         simulate=False)
    assert read["results"] == []
    assert (ws / "log" / "sim" / "marker").exists()
    assert [v["kind"] for v in read["violations"]] == ["tran_step_coarse"]
    assert read["violations"][0] in real["violations"]
    assert len(real["violations"]) == 2


def _coarse_ws(tmp_path, monkeypatch, tran, control, bounds=None):
    """A widget bench with 100 ps source edges, `tran` and `control`."""
    ws = make_ws(tmp_path)
    _capture_ngspice(monkeypatch, CLEAN_MEASURE_STDOUT)
    (ws / "tb" / "widget_tb.cir").write_text(BENCH_TEMPLATE.replace(
        "op\n", f"{tran}\n{control}\n").replace(
        "vdd vdd 0 {{VDD}}\n",
        "vdd vdd 0 {{VDD}}\nvclk clk 0 pulse(0 3.3 5n 100p 100p 5n 20n)\n"),
        encoding="utf-8")
    if bounds:
        (ws / "tb" / "widget_tb.bounds.json").write_text(
            json.dumps(bounds), encoding="utf-8")
    result = sim_run.run_workspace_benches(ws, corner_names=["tt"])
    return [v for v in result["violations"] if v["kind"] == "tran_step_coarse"]


def test_a_bounded_peak_across_an_edge_at_a_coarse_step_is_an_error(
        tmp_path, monkeypatch):
    # #473: 5 past failures were only warned about
    peak = "meas tran vout MAX v(clk)"
    for i, tran in enumerate(("tran 0.1n 40n", ".tran 0.1n 40n")):
        found = _coarse_ws(tmp_path / str(i), monkeypatch, tran, peak)
        assert [v["severity"] for v in found] == ["error"]
        assert "vout MAX" in found[0]["refs"] and "vout MAX" in found[0]["msg"]
    assert _coarse_ws(tmp_path / "fine", monkeypatch,
                      "tran 0.1n 40n 0 4p", peak) == []


def test_a_coarse_step_with_no_bounded_measure_on_an_edge_only_warns(
        tmp_path, monkeypatch):
    windowed = "meas tran vout MAX v(clk) from=6n to=10n"
    crossing = "meas tran vout trig v(clk) val=1 rise=1 targ v(q) val=1 rise=1"
    peak = "meas tran vout MAX v(clk)"
    for i, (control, bounds) in enumerate((
            (windowed, None), (crossing, None),
            (peak, [{"measure": "vout", "max": 1.5, "severity": "warning"}]))):
        found = _coarse_ws(tmp_path / str(i), monkeypatch, "tran 0.1n 40n",
                           control, bounds)
        assert [v["severity"] for v in found] == ["warning"], control


def test_a_bench_that_did_not_settle_is_a_finding_not_a_number(tmp_path, monkeypatch):
    # the shakedown's step bench read "99 ns" off a 100 ns window; a bench
    # built on templates/step_settle_tb.cir says not_settled instead
    ws = make_ws(tmp_path)
    _capture_ngspice(monkeypatch, "\n  Measurements for Transient Analysis\n"
                                  "vout = not_settled\n")
    result = sim_run.run_workspace_benches(ws, corner_names=["tt"])
    assert [v["kind"] for v in result["violations"]] == ["sim_not_settled"]
    assert "did not settle within" in result["violations"][0]["msg"]


@pytest.mark.parametrize("value", ["0", "-5", "soon", "7200"])
def test_bench_timeout_outside_the_cap_is_an_error(tmp_path, monkeypatch, value):
    ws = make_ws(tmp_path)
    _capture_ngspice(monkeypatch, CLEAN_MEASURE_STDOUT)
    (ws / "tb" / "widget_tb.cir").write_text(
        f"* sim_timeout_s: {value}\n" + BENCH_TEMPLATE, encoding="utf-8")
    with pytest.raises(CheckError, match="sim_timeout_s"):
        sim_run.run_workspace_benches(ws, corner_names=["tt"])


def test_run_workspace_benches_nonzero_exit_with_no_measures_fails(tmp_path):
    ws = make_ws(tmp_path)
    eda = make_fake_eda(tmp_path, "", stderr="Error: unknown subckt\n",
                        exit_code=1)
    result = sim_run.run_workspace_benches(ws, eda_bin=eda, corner_names=["tt"])
    kinds = {v["kind"] for v in result["violations"]}
    assert "sim_measure_missing" in kinds or "sim_engine_error_unknown_subckt" in kinds


def test_run_workspace_benches_sweeps_default_corners(tmp_path):
    ws = make_ws(tmp_path)
    eda = make_fake_eda(tmp_path, CLEAN_MEASURE_STDOUT)
    result = sim_run.run_workspace_benches(ws, eda_bin=eda)  # no corner_names
    names = {r["corner"] for r in result["results"]}
    assert names == {"tt", "ss", "ff", "sf", "fs"}


def test_deck_actually_contains_the_requested_corner_and_temp(tmp_path):
    ws = make_ws(tmp_path)
    eda = make_fake_eda(tmp_path, CLEAN_MEASURE_STDOUT)
    result = sim_run.run_workspace_benches(ws, eda_bin=eda, corner_names=["ss"])
    deck_text = Path(result["results"][0]["deck"]).read_text(encoding="utf-8")
    assert "sm141064.spice' ss" in deck_text
    assert ".temp 125" in deck_text
    assert "vdd vdd 0 2.97" in deck_text  # 3.3 * 0.9


def test_missing_supply_vdd_raises(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "spec" / "spec.yaml").write_text("top: widget\nrequirements: []\n",
                                           encoding="utf-8")
    eda = make_fake_eda(tmp_path, CLEAN_MEASURE_STDOUT)
    with pytest.raises(CheckError):
        sim_run.run_workspace_benches(ws, eda_bin=eda, corner_names=["tt"])


def test_no_bench_with_bounds_sidecar_raises(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "tb" / "widget_tb.bounds.json").unlink()
    eda = make_fake_eda(tmp_path, CLEAN_MEASURE_STDOUT)
    with pytest.raises(CheckError):
        sim_run.run_workspace_benches(ws, eda_bin=eda, corner_names=["tt"])


# ---------------------------------------------------------------------- CLI

def test_cli_reports_pass_as_json(tmp_path, capsys, monkeypatch):
    ws = make_ws(tmp_path)
    eda = make_fake_eda(tmp_path, CLEAN_MEASURE_STDOUT)
    monkeypatch.setattr(sim_run, "EDA_BIN", eda)
    code = sim_run.main(["--workspace", str(ws), "--corners", "tt"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["status"] == "pass"


def test_netlist_path_is_absolute_for_a_relative_workspace(tmp_path, monkeypatch):
    # ngspice runs with cwd=log/sim, so a relative --workspace (the form
    # SKILL.md shows) once rendered an .include no deck could find
    monkeypatch.chdir(tmp_path)
    corner = {"process": "typical", "temp_c": 27, "supply_pct": 0}
    rel = sim_run.build_subs(tmp_path, Path("blocks/b/netlist/b.cir"), corner, 3.3, {})
    assert rel["NETLIST"] == str(tmp_path / "blocks/b/netlist/b.cir")
    absolute = tmp_path / "x.cir"
    assert sim_run.build_subs(tmp_path, absolute, corner, 3.3, {})["NETLIST"] == str(absolute)


# ------------------------------------------------- corners no bound scores

def make_corner_gated_eda(tmp_path: Path) -> Path:
    """A fake eda that answers like a bench gating its own analysis on tt:
    a clean measure for the `__tt.cir` deck, ngspice's empty-run text for
    any other corner's deck."""
    fake_root = tmp_path / "fake_toolchain"
    (fake_root / "foss" / "pdks" / "gf180mcuD").mkdir(parents=True)
    script = tmp_path / "fake_eda_gated"
    script.write_text(
        "#!/usr/bin/env bash\n"
        "if [ \"$1\" = --print-toolchain-root ]; then\n"
        f"  echo '{fake_root}'\n"
        "  exit 0\n"
        "fi\n"
        "case \"$3\" in\n"
        f"  *__tt.cir) cat <<'STDOUT'\n{CLEAN_MEASURE_STDOUT}\nSTDOUT\n;;\n"
        "  *) echo 'Error: incomplete or empty netlist' >&2\n"
        "     echo 'Note: No ngspice simulations run' >&2 ;;\n"
        "esac\n",
        encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_tt_only_bench_runs_once_at_tt_and_lists_the_rest_not_scored(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "tb" / "widget_tb.bounds.json").write_text(json.dumps(
        [{"measure": "vout", "min": 1.0, "max": 1.5, "corners": ["tt"]}]),
        encoding="utf-8")
    eda = make_corner_gated_eda(tmp_path)
    result = sim_run.run_workspace_benches(
        ws, eda_bin=eda, corner_names=["tt", "ss", "ff", "sf", "fs"])
    assert [r["corner"] for r in result["results"]] == ["tt"]
    assert result["not_scored"] == [
        {"bench": "widget_tb.cir", "corner": c,
         "reason": "no bound in the sidecar is scored at this corner"}
        for c in ("ss", "ff", "sf", "fs")]
    assert result["violations"] == []
    assert not list((ws / "log" / "sim").glob("*__ss.cir"))


def test_all_scoped_bound_still_runs_at_every_corner(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "tb" / "widget_tb.bounds.json").write_text(json.dumps(
        [{"measure": "vout", "min": 1.0, "max": 1.5, "corners": ["tt"]},
         {"measure": "vout", "min": 0.0, "max": 3.0}]), encoding="utf-8")
    eda = make_corner_gated_eda(tmp_path)
    result = sim_run.run_workspace_benches(
        ws, eda_bin=eda, corner_names=["tt", "ss"])
    assert [r["corner"] for r in result["results"]] == ["tt", "ss"]
    assert result["not_scored"] == []
    # ss ran, so the gated bench's empty run there is still reported
    assert any(v["kind"].startswith("sim_engine_error")
               for v in result["violations"])


def test_bench_run_at_no_corner_is_a_finding(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "tb" / "widget_tb.bounds.json").write_text(json.dumps(
        [{"measure": "vout", "min": 1.0, "max": 1.5, "corners": ["tt"]}]),
        encoding="utf-8")
    eda = make_corner_gated_eda(tmp_path)
    result = sim_run.run_workspace_benches(
        ws, eda_bin=eda, corner_names=["ss", "ff"])
    assert result["results"] == []
    assert [c["corner"] for c in result["not_scored"]] == ["ss", "ff"]
    assert [(v["kind"], v["severity"]) for v in result["violations"]] == [
        ("sim_bench_not_run", "error")]


def test_skip_unscored_false_runs_every_bench(tmp_path):
    ws = make_ws(tmp_path)
    (ws / "tb" / "widget_tb.bounds.json").write_text(json.dumps(
        [{"measure": "vout", "min": 1.0, "max": 1.5, "corners": ["ss"]}]),
        encoding="utf-8")
    eda = make_corner_gated_eda(tmp_path)
    result = sim_run.run_workspace_benches(
        ws, eda_bin=eda, corner_names=["tt"], skip_unscored=False)
    assert [r["corner"] for r in result["results"]] == ["tt"]
    assert result["not_scored"] == []
    assert result["violations"] == []
