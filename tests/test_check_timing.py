"""engine/scripts/check_timing.py: the timing gate (docs/design.md 1.5's
timing row, "### M4."). Fakes `eda sta`'s own output (never the real
OpenSTA - tests/smoke-harden.sh runs that) to prove the gate's failure
classification: a launcher that never produces a parseable "worst slack"
line is a refusal, a negative slack is a finding, never a silent pass.
"""
from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
SCRIPTS = ENGINE / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))

import check_timing  # noqa: E402
import pytest  # noqa: E402
import ttlib  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures" / "opensta"
# the clock uncertainty read-back (#73) as LibreLane's base.sdc leaves it:
# CLOCK_UNCERTAINTY_CONSTRAINT's 0.25 ns on the one clock
CLEAN_UNCERTAINTY = ("chipflow_clock_uncertainty_begin\nchipflow_clock clk\n"
                     "set_clock_uncertainty 0.2500 clk\n"
                     "chipflow_clock_uncertainty_end\n"
                     # the critical-path net listing (#77), no paths
                     "chipflow_xc_begin\nchipflow_xc_end\n"
                     # the crosstalk bound (#76), clean
                     "chipflow_si_bound_begin\nworst slack max 7.50\n"
                     "worst slack min 0.20\nchipflow_si_bound_end\n")
# the per-clock worst slack (#497), the one clock at the overall slack
CLEAN_CLOCK_SLACK = ("chipflow_clock_slack_begin\n"
                     "chipflow_clock_slack max 7.97 {clk}\n"
                     "chipflow_clock_slack min 2.23 {clk}\n"
                     "chipflow_clock_slack_end\n")
# check_setup and the min pulse width/min period/clock gating sections as a
# clean OpenSTA 3.1.0 run prints them (markers only, no findings).
CLEAN_SIGNOFF = ("chipflow_check_setup_begin\n"
                 + "".join(f"chipflow_section {s}\n"
                           for s in check_timing.SIGNOFF_SECTIONS)
                 + "chipflow_section end\n"
                 + "chipflow_ideal_clocks_begin\nchipflow_ideal_clocks_end\n"
                 + CLEAN_CLOCK_SLACK + CLEAN_UNCERTAINTY)
CLEAN_COUNTS = ("chipflow_violation_counts slew 0 cap 0 fanout 0\n"
                + CLEAN_SIGNOFF)


def make_ws_with_harden(tmp_path: Path, corners=("nom_tt_025C_3v30",)) -> Path:
    ws = tmp_path / "ws"
    (ws / "spec").mkdir(parents=True)
    (ws / "spec" / "spec.yaml").write_text(
        "top: counter8\nrequirements: []\n"
        "ports: {clk: {dir: input, width: 1}}\n"
        "tt_pins: {clk: clk}\n", encoding="utf-8")
    final = ws / "harden" / "runs" / "run" / "final"
    top = "tt_um_counter8"
    for corner in corners:
        (final / "lib" / corner).mkdir(parents=True)
        (final / "nl").mkdir(parents=True, exist_ok=True)
        (final / "nl" / f"{top}.nl.v").write_text("x", encoding="utf-8")
        (final / "sdc").mkdir(parents=True, exist_ok=True)
        (final / "sdc" / f"{top}.sdc").write_text("x", encoding="utf-8")
        bucket = corner.split("_", 1)[0]
        (final / "spef" / bucket).mkdir(parents=True, exist_ok=True)
        (final / "spef" / bucket / f"{top}.{bucket}.spef").write_text("x", encoding="utf-8")
    # the run's resolved config, recorded where harden ran (here: a design
    # directory somewhere else, as when the workspace was copied since).
    (ws / "harden" / "flow.sdc").write_text("x", encoding="utf-8")
    (final.parent / "resolved.json").write_text(json.dumps({
        "meta": {"version": 1},
        "DESIGN_DIR": "/elsewhere/ws/harden",
        "SIGNOFF_SDC_FILE": "/elsewhere/ws/harden/flow.sdc",
        "PNR_SDC_FILE": "/elsewhere/ws/harden/flow.sdc",
        "CLOCK_PERIOD": 20.0,
        "CLOCK_PORT": "clk",
        "IO_DELAY_CONSTRAINT": 20,
        "RUN_MCSTA": True,
        "STA_CORNERS": ["nom_tt_025C_3v30", "max_ss_125C_3v00"],
        "SYNTH_DRIVING_CELL": "gf180mcu_fd_sc_mcu7t5v0__inv_1/ZN",
        "EXTRA_LIBS": None,
    }), encoding="utf-8")
    return ws


def _no_xcheck(r, *args):
    """pex_xcheck for a test about something else: the fixtures' STA output
    lists no critical path, which the real cross-check refuses (#77's own
    tests go through _xc_gate)."""
    return {"corner": r["corner"], "extractor": "magic",
            **pexlib.compare([], {}, {}, {}, {}),
            "skipped": "not under test"}


_REAL_ASYNC_RELEASE_PINS = check_timing.async_release_pins


def _patch_common(monkeypatch, tmp_path, xcheck=False):
    if not xcheck:
        monkeypatch.setattr(check_timing, "pex_xcheck", _no_xcheck)
    # a fake, always-existing liberty file - the real one lives in the PDK,
    # outside anything this test controls or needs.
    fake_lib = tmp_path / "fake.lib"
    fake_lib.write_text("x", encoding="utf-8")
    monkeypatch.setattr(ttlib, "stdcell_liberty_path", lambda corner, pdk_root: fake_lib)

    def fake_pdk_root(*a, **kw):
        return Path("/fake/toolchain/foss/pdks")
    monkeypatch.setattr(check_timing, "_pdk_root", fake_pdk_root)
    scripts = tmp_path / "librelane_scripts"
    scripts.mkdir(exist_ok=True)
    (scripts / "base.sdc").write_text("x", encoding="utf-8")
    monkeypatch.setattr(check_timing, "_scripts_dir", lambda pdk_root: scripts)
    # no real netlist here: no async reset pins to judge (#555)
    if check_timing.async_release_pins is _REAL_ASYNC_RELEASE_PINS:
        monkeypatch.setattr(check_timing, "async_release_pins",
                            lambda *a: set())


def test_no_harden_output_refuses(tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "spec").mkdir(parents=True)
    (ws / "spec" / "spec.yaml").write_text(
        "top: counter8\nrequirements: []\nports: {}\ntt_pins: {}\n",
        encoding="utf-8")
    code = check_timing.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "has not produced" in out["error"]


def test_sta_with_no_parseable_slack_refuses(tmp_path, monkeypatch, capsys):
    ws = make_ws_with_harden(tmp_path)
    _patch_common(monkeypatch, tmp_path)

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="Error: something broke\n", stderr="")
    monkeypatch.setattr(check_timing.checklib, "run_tool", fake_run)

    code = check_timing.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "no parseable worst-slack" in out["error"]


def test_negative_setup_slack_is_a_violation(tmp_path, monkeypatch, capsys):
    ws = make_ws_with_harden(tmp_path, corners=("max_ss_125C_3v00",))
    _patch_common(monkeypatch, tmp_path)

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 0, stdout="worst slack max -0.06\nworst slack min 2.23\n" + CLEAN_COUNTS, stderr="")
    monkeypatch.setattr(check_timing.checklib, "run_tool", fake_run)

    code = check_timing.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert out["status"] == "violations"
    kinds = {v["kind"] for v in out["violations"]}
    assert "setup_violation" in kinds


def test_infinite_slack_is_a_clock_unconstrained_violation_not_a_pass(tmp_path, monkeypatch, capsys):
    ws = make_ws_with_harden(tmp_path, corners=("nom_tt_025C_3v30",))
    _patch_common(monkeypatch, tmp_path)

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 0, stdout="worst slack max INF\nworst slack min INF\n" + CLEAN_COUNTS, stderr="")
    monkeypatch.setattr(check_timing.checklib, "run_tool", fake_run)

    code = check_timing.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert out["status"] == "violations"
    kinds = {v["kind"] for v in out["violations"]}
    assert kinds == {"clock_unconstrained"}
    assert "setup_violation" not in kinds and "hold_violation" not in kinds
    # never Infinity in the JSON payload
    corner = out["corners"]["nom_tt_025C_3v30"]
    assert corner["setup_ws"] is None and corner["hold_ws"] is None
    text = json.dumps(out)
    assert "Infinity" not in text


def test_all_corners_positive_slack_pass(tmp_path, monkeypatch, capsys):
    ws = make_ws_with_harden(tmp_path, corners=("nom_tt_025C_3v30", "max_ss_125C_3v00"))
    _patch_common(monkeypatch, tmp_path)

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 0, stdout="worst slack max 7.97\nworst slack min 2.23\n" + CLEAN_COUNTS, stderr="")
    monkeypatch.setattr(check_timing.checklib, "run_tool", fake_run)

    code = check_timing.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["status"] == "pass"
    assert len(out["corners"]) == 2

    # Regression: the per-corner .sta_<corner>.tcl scratch file used to be
    # written straight into harden/runs/run/final/, the exact tree the
    # "harden" artifact-kind's dir_text hash recursively covers
    # (invalidation.yaml) - a write there staled every OTHER gate that also
    # reads "harden". It must land under ws/log/timing_work/ instead, and
    # final/ must stay exactly what harden itself produced (nothing new).
    final_dir = ws / "harden" / "runs" / "run" / "final"
    assert not list(final_dir.glob(".sta_*")), \
        "check_timing wrote a scratch file into final_dir"
    work_dir = ws / "log" / "timing_work"
    assert len(list(work_dir.glob(".sta_*.tcl"))) == 2, \
        "expected one .sta_<corner>.tcl per corner under ws/log/timing_work/"


def _check_types_with_good_slack() -> str:
    """The real OpenSTA 3.1.0 report_check_types -violators output (a tiny
    design with a forced slew, capacitance and fanout violation), with its
    slack lines swapped for positive ones so only the check-types section
    can fail the gate."""
    lines = (FIXTURES / "check_types_violators.txt").read_text(
        encoding="utf-8").splitlines()
    body = [ln for ln in lines if not ln.startswith("worst slack")]
    return ("worst slack max 7.97\nworst slack min 2.23\n" + "\n".join(body)
            + "\n" + CLEAN_SIGNOFF)


def test_parse_check_types_reads_the_real_opensta_format():
    parsed = check_timing.parse_check_types(_check_types_with_good_slack())
    assert parsed["slew"]["count"] == 25 and len(parsed["slew"]["pins"]) == 25
    assert parsed["cap"]["count"] == 8 and len(parsed["cap"]["pins"]) == 8
    assert parsed["fanout"] == {"count": 1, "pins": ["u0/ZN"]}
    assert "b0/ZN" in parsed["cap"]["pins"]


def test_parse_check_types_without_counts_line_refuses():
    text = (FIXTURES / "check_types_violators.txt").read_text(encoding="utf-8")
    text = "\n".join(ln for ln in text.splitlines()
                     if not ln.startswith(check_timing.COUNTS_MARK))
    with pytest.raises(check_timing.CheckError, match="never ran"):
        check_timing.parse_check_types(text)


def test_cap_and_fanout_violators_fail_with_positive_slack(tmp_path, monkeypatch, capsys):
    ws = make_ws_with_harden(tmp_path)
    _patch_common(monkeypatch, tmp_path)
    out_text = _check_types_with_good_slack()

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=out_text, stderr="")
    monkeypatch.setattr(check_timing.checklib, "run_tool", fake_run)

    code = check_timing.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    msgs = [v["msg"] for v in out["violations"]]
    assert any("max cap: 8" in m for m in msgs), msgs
    assert any("max fanout: 1" in m and "u0/ZN" in m for m in msgs), msgs
    assert any("max slew: 25" in m for m in msgs), msgs


def test_counts_line_missing_from_real_run_refuses(tmp_path, monkeypatch, capsys):
    ws = make_ws_with_harden(tmp_path)
    _patch_common(monkeypatch, tmp_path)

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 0, stdout="worst slack max 7.97\nworst slack min 2.23\n", stderr="")
    monkeypatch.setattr(check_timing.checklib, "run_tool", fake_run)

    code = check_timing.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert check_timing.COUNTS_MARK in out["error"]


TINY_NETLIST = """module tt_um_tiny(input clk, input a, output [7:0] y);
 wire n;
 gf180mcu_fd_sc_mcu7t5v0__inv_1 u0(.I(a), .ZN(n));
""" + "".join(f" gf180mcu_fd_sc_mcu7t5v0__inv_1 b{i}(.I(n), .ZN(y[{i}]));\n"
              for i in range(8)) + "endmodule\n"

TINY_SPEF = """*SPEF "IEEE 1481-1998"
*DESIGN "tt_um_tiny"
*DATE "x"
*VENDOR "x"
*PROGRAM "x"
*VERSION "x"
*DESIGN_FLOW "x"
*DIVIDER /
*DELIMITER :
*BUS_DELIMITER [ ]
*T_UNIT 1 NS
*C_UNIT 1 PF
*R_UNIT 1 OHM
*L_UNIT 1 HENRY

*D_NET n 0.001
*CONN
*I u0:ZN O
*I b0:I I
*END
"""

TINY_SDC = """create_clock -name clk -period 100 [get_ports clk]
set_input_delay 0 -clock clk [get_ports a]
set_output_delay 0 -clock clk [get_ports y]
"""


@pytest.mark.slow
@pytest.mark.parametrize("extra_sdc,expect", [
    ("", []),
    ("set_max_fanout 4 [current_design]\n", ["max fanout: 1"]),
    ("set_load 0.5 [get_ports y]\n", ["max cap: 8"]),
])
def test_real_opensta_catches_fanout_and_cap(tmp_path, extra_sdc, expect):
    """Real OpenSTA on an eight-way fanout: clean as written, and red on a
    fanout limit or an output load it breaks - with timing slack still
    positive, so only the check-types section can catch it."""
    corner = "nom_tt_025C_3v30"
    final = tmp_path / "final"
    for sub in ("nl", "sdc", "spef/nom"):
        (final / sub).mkdir(parents=True)
    (final / "nl" / "tt_um_tiny.nl.v").write_text(TINY_NETLIST, encoding="utf-8")
    (final / "sdc" / "tt_um_tiny.sdc").write_text(TINY_SDC + extra_sdc, encoding="utf-8")
    (final / "spef" / "nom" / "tt_um_tiny.nom.spef").write_text(TINY_SPEF, encoding="utf-8")
    r = check_timing.run_corner(final, "tt_um_tiny", corner,
                                check_timing._pdk_root(), tmp_path,
                                final / "sdc" / "tt_um_tiny.sdc", "")
    assert r["setup_ws"] > 0 and r["hold_ws"] > 0, r
    for want in expect:
        assert any(v.startswith(want) for v in r["violators"]), r
    if not expect:
        assert r["violators"] == [], r


# pll's harden/constraints.sdc shape: a clock period picked from the loaded
# std-cell liberty's name, so only an SDC read per corner gets it right.
PER_CORNER_SDC = """proc tiny_period {} {
    foreach lib [get_libs *] {
        if {[string match *__ss_* [get_name $lib]]} { return 100 }
    }
    return $::env(CLOCK_PERIOD)
}
create_clock -name clk -period [tiny_period] [get_ports clk]
set_input_delay 0 -clock clk [get_ports a]
set_output_delay 0 -clock clk [get_ports y]
"""


@pytest.mark.slow
def test_real_opensta_reads_a_per_corner_sdc_per_corner(tmp_path):
    """Real OpenSTA: an SDC whose clock period comes from the corner's
    liberty (100 ns at ss) and from ::env(CLOCK_PERIOD) (10 ns elsewhere)
    gets each corner's own period, with the run's config in ::env."""
    final = tmp_path / "ws" / "harden" / "runs" / "run" / "final"
    (final / "nl").mkdir(parents=True)
    (final / "nl" / "tt_um_tiny.nl.v").write_text(TINY_NETLIST, encoding="utf-8")
    for bucket in ("nom", "max"):
        (final / "spef" / bucket).mkdir(parents=True)
        (final / "spef" / bucket / f"tt_um_tiny.{bucket}.spef").write_text(
            TINY_SPEF, encoding="utf-8")
    harden = tmp_path / "ws" / "harden"
    (harden / "constraints.sdc").write_text(PER_CORNER_SDC, encoding="utf-8")
    (final.parent / "resolved.json").write_text(json.dumps({
        "DESIGN_DIR": "/elsewhere/harden",
        "SIGNOFF_SDC_FILE": "/elsewhere/harden/constraints.sdc",
        "CLOCK_PERIOD": 10, "IO_DELAY_CONSTRAINT": 20,
        "TIME_DERATING_CONSTRAINT": 0, "MAX_FANOUT_CONSTRAINT": 10,
        "CLOCK_UNCERTAINTY_CONSTRAINT": 0.25,
        "CLOCK_TRANSITION_CONSTRAINT": 0.15, "OUTPUT_CAP_LOAD": 5,
    }), encoding="utf-8")
    pdk_root = check_timing._pdk_root()
    sdc, env_tcl = check_timing.signoff_sdc(tmp_path / "ws", final.parent,
                                            pdk_root)
    assert sdc == harden / "constraints.sdc"
    tt = check_timing.run_corner(final, "tt_um_tiny", "nom_tt_025C_3v30",
                                 pdk_root, tmp_path, sdc, env_tcl)
    ss = check_timing.run_corner(final, "tt_um_tiny", "max_ss_125C_3v00",
                                 pdk_root, tmp_path, sdc, env_tcl)
    # one inverter pair's delay is well under a nanosecond: the slacks sit
    # near each corner's own period
    assert 9 < tt["setup_ws"] < 10, tt
    assert 98 < ss["setup_ws"] < 100, ss


def _sta_scripts(ws: Path) -> dict:
    return {p.name: p.read_text(encoding="utf-8")
            for p in (ws / "log" / "timing_work").glob(".sta_*.tcl")}


def _passing_sta(monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 0, stdout="worst slack max 7.97\nworst slack min 2.23\n"
            + CLEAN_COUNTS, stderr="")
    monkeypatch.setattr(check_timing.checklib, "run_tool", fake_run)


def test_each_corner_reads_the_signoff_sdc_under_librelanes_env(
        tmp_path, monkeypatch, capsys):
    """The signoff SDC itself, not final/sdc (one step's write_sdc, frozen
    at whichever corner it had loaded), read once per corner with the run's
    config in ::env as LibreLane's STAPostPNR has it, so an SDC that picks a
    value per corner gets each corner's own."""
    ws = make_ws_with_harden(tmp_path, corners=("nom_tt_025C_3v30",
                                                "max_ss_125C_3v00"))
    _patch_common(monkeypatch, tmp_path)
    _passing_sta(monkeypatch)
    assert check_timing.main(["--workspace", str(ws)]) == 0
    scripts = _sta_scripts(ws)
    assert set(scripts) == {".sta_nom_tt_025C_3v30.tcl",
                            ".sta_max_ss_125C_3v00.tcl"}
    harden = ws / "harden"
    for name, tcl in scripts.items():
        corner = name[len(".sta_"):-len(".tcl")]
        assert "final/sdc" not in tcl
        assert f"read_sdc {harden / 'flow.sdc'}\n" in tcl
        # DESIGN_DIR and the paths under it rebased onto this workspace
        assert f"set ::env(DESIGN_DIR) {harden}\n" in tcl
        assert f"set ::env(SIGNOFF_SDC_FILE) {harden / 'flow.sdc'}\n" in tcl
        assert "/elsewhere" not in tcl
        assert "set ::env(CLOCK_PERIOD) 20.0\n" in tcl
        assert "set ::env(RUN_MCSTA) 1\n" in tcl
        assert ("set ::env(STA_CORNERS) "
                "\"nom_tt_025C_3v30 max_ss_125C_3v00\"\n") in tcl
        assert "EXTRA_LIBS" not in tcl and "::env(meta)" not in tcl
        assert "set ::env(OPENLANE_SDC_IDEAL_CLOCKS) 0\n" in tcl
        assert f"set ::env(_CURRENT_CORNER_NAME) {corner}\n" in tcl
        assert "set ::env(IO_PCT)" in tcl
        # everything set before the SDC is read
        assert tcl.index("::env(DESIGN_DIR)") < tcl.index("read_sdc")
        assert tcl.index("read_liberty") < tcl.index("read_sdc")


def test_no_design_sdc_reads_librelanes_base_sdc(tmp_path, monkeypatch,
                                                  capsys):
    ws = make_ws_with_harden(tmp_path)
    resolved = ws / "harden" / "runs" / "run" / "resolved.json"
    config = json.loads(resolved.read_text(encoding="utf-8"))
    config["SIGNOFF_SDC_FILE"] = config["PNR_SDC_FILE"] = None
    config["FALLBACK_SDC"] = "/an/older/tree/librelane/scripts/base.sdc"
    resolved.write_text(json.dumps(config), encoding="utf-8")
    _patch_common(monkeypatch, tmp_path)
    _passing_sta(monkeypatch)
    assert check_timing.main(["--workspace", str(ws)]) == 0
    tcl = next(iter(_sta_scripts(ws).values()))
    base = tmp_path / "librelane_scripts" / "base.sdc"
    assert f"read_sdc {base}\n" in tcl
    assert f"set ::env(SCRIPTS_DIR) {base.parent}\n" in tcl


def test_no_resolved_config_refuses(tmp_path, monkeypatch, capsys):
    ws = make_ws_with_harden(tmp_path)
    (ws / "harden" / "runs" / "run" / "resolved.json").unlink()
    _patch_common(monkeypatch, tmp_path)
    _passing_sta(monkeypatch)
    code = check_timing.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "resolved.json" in out["error"]


def test_missing_signoff_sdc_refuses(tmp_path, monkeypatch, capsys):
    ws = make_ws_with_harden(tmp_path)
    (ws / "harden" / "flow.sdc").unlink()
    _patch_common(monkeypatch, tmp_path)
    _passing_sta(monkeypatch)
    code = check_timing.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "signoff SDC" in out["error"]


def test_value_to_tcl_matches_librelane():
    assert check_timing.value_to_tcl(True) == "1"
    assert check_timing.value_to_tcl(3) == "3"
    assert check_timing.value_to_tcl(["a b", "c"]) == '"a b" c'
    assert check_timing.value_to_tcl({"k": [1, 2]}) == 'k "1 2"'
    assert check_timing.tcl_escape("") == '""'
    assert check_timing.tcl_escape('x $y [z] "q"') == r'"x \$y \[z] \"q\""'



# ------------------------------------------------- check_setup (issue #70)
# and min pulse width / min period / clock gating (issue #72). Fixtures are
# real OpenSTA 3.1.0 transcripts of run_corner's own script on the tiny
# designs below (TINY2_*).

def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _good_slack(text: str) -> str:
    body = [ln for ln in text.splitlines() if not ln.startswith("worst slack")]
    return ("worst slack max 7.97\nworst slack min 2.23\n"
            "chipflow_ideal_clocks_begin\nchipflow_ideal_clocks_end\n"
            + CLEAN_CLOCK_SLACK + CLEAN_UNCERTAINTY + "\n".join(body)
            + "\n")


def test_parse_check_setup_reads_unclocked_and_unconstrained():
    found = check_timing.parse_check_setup(_fixture("check_setup_unclocked.txt"))
    assert found == {"unclocked_register": ["f2/CLK"],
                     "unconstrained_endpoint": ["z", "f2/D"]}


def test_parse_check_setup_reads_a_loop_and_multiple_clocks():
    found = check_timing.parse_check_setup(
        _fixture("check_setup_loop_multiclock.txt"))
    assert found["multiple_clock"] == ["f0/CLK"]
    # the loop listing's "| loop cut point" and dashed rule are not items
    assert found["combinational_loop"] == ["x1/ZN", "x2/I", "x2/ZN", "x1/A2"]


def test_parse_check_setup_keeps_an_unknown_heading():
    text = ("chipflow_check_setup_begin\n"
            "Warning: There are 2 frobbed widgets.\n  u1\n  u2\n"
            "chipflow_section min_pulse_width\n")
    assert check_timing.parse_check_setup(text) == {
        "frobbed widgets": ["u1", "u2"]}


def test_parse_check_setup_without_marker_refuses():
    with pytest.raises(check_timing.CheckError, match="check_setup never ran"):
        check_timing.parse_check_setup("worst slack max 1\n")


def test_parse_signoff_reads_min_period_and_pulse_width():
    found = check_timing.parse_signoff_checks(_fixture("signoff_min_period.txt"))
    assert found["min_period"] == ["f0/CLK", "f1/CLK", "f3/CLK", "fd/CLK"]
    assert found["min_pulse_width"] == ["f3/CLK (high)"]
    assert found["clock_gating_setup"] == [] == found["clock_gating_hold"]


def test_parse_signoff_reads_clock_gating():
    found = check_timing.parse_signoff_checks(_fixture("signoff_clock_gating.txt"))
    assert found["clock_gating_hold"] == ["gated clock (slack -10.00)"]
    assert found["clock_gating_setup"] == []


def test_parse_signoff_reads_recovery_and_removal():
    found = check_timing.parse_signoff_checks(
        _fixture("signoff_recovery_removal.txt"))
    assert found["recovery"] == ["f0 (slack -0.70)"]
    assert found["removal"] == ["f0 (slack -1.46)"]
    assert found["min_period"] == [] and found["clock_gating_hold"] == []


@pytest.mark.parametrize("drop", ["chipflow_section end",
                                  "chipflow_section min_period",
                                  "chipflow_section recovery"])
def test_parse_signoff_with_a_missing_marker_refuses(drop):
    text = "\n".join(ln for ln in CLEAN_SIGNOFF.splitlines() if ln != drop)
    with pytest.raises(check_timing.CheckError):
        check_timing.parse_signoff_checks(text)


def _gate(tmp_path, monkeypatch, capsys, sta_out, spec_extra="",
          files=None):
    ws = make_ws_with_harden(tmp_path)
    for rel, text in (files or {}).items():
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(text, encoding="utf-8")
    if spec_extra:
        spec = ws / "spec" / "spec.yaml"
        spec.write_text(spec.read_text(encoding="utf-8") + spec_extra,
                        encoding="utf-8")
    _patch_common(monkeypatch, tmp_path)

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=sta_out, stderr="")
    monkeypatch.setattr(check_timing.checklib, "run_tool", fake_run)
    code = check_timing.main(["--workspace", str(ws)])
    return code, json.loads(capsys.readouterr().out)


def test_unclocked_bank_fails_with_finite_positive_slack(tmp_path, monkeypatch, capsys):
    """#70's fault: one register bank clocked by a divider flop with no
    create_generated_clock. The rest of the design has finite, positive
    slack - the old gate passed it."""
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      _good_slack(_fixture("check_setup_unclocked.txt")))
    assert code == 1, out
    kinds = {v["kind"] for v in out["violations"]}
    assert kinds == {"unclocked_register", "unconstrained_endpoint"}, kinds
    unclocked = next(v for v in out["violations"]
                     if v["kind"] == "unclocked_register")
    assert unclocked["refs"] == ["f2/CLK"] and "f2/CLK" in unclocked["msg"]


def test_unconstrained_ok_waives_named_endpoints_only(tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      _good_slack(_fixture("check_setup_unclocked.txt")),
                      "timing: {unconstrained_ok: [z, 'f2/*']}\n")
    assert code == 1, out
    # the endpoints are waived; the unclocked register is not
    assert {v["kind"] for v in out["violations"]} == {"unclocked_register"}


def test_unconstrained_ok_not_a_list_refuses(tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys, _good_slack(
        "chipflow_violation_counts slew 0 cap 0 fanout 0\n" + CLEAN_SIGNOFF),
        "timing: {unconstrained_ok: z}\n")
    assert code == 2, out
    assert "unconstrained_ok" in out["error"]


def test_multiple_clocks_are_a_fact_not_a_failure(tmp_path, monkeypatch, capsys):
    text = _fixture("check_setup_loop_multiclock.txt")
    code, out = _gate(tmp_path, monkeypatch, capsys, _good_slack(text))
    assert code == 1, out
    assert {v["kind"] for v in out["violations"]} == {"combinational_loop"}
    corner = out["corners"]["nom_tt_025C_3v30"]
    assert corner["multiple_clock"] == ["f0/CLK"]


@pytest.mark.parametrize("fixture,kinds", [
    ("signoff_min_period.txt", {"min_period_violation",
                                "min_pulse_width_violation"}),
    ("signoff_clock_gating.txt", {"clock_gating_violation"}),
    # #195: a reset released too late and too early for the flop
    ("signoff_recovery_removal.txt", {"recovery_violation",
                                      "removal_violation"}),
])
def test_signoff_checks_fail_with_positive_slack(tmp_path, monkeypatch, capsys,
                                                 fixture, kinds):
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      _good_slack(_fixture(fixture)))
    assert code == 1, out
    assert {v["kind"] for v in out["violations"]} == kinds


TINY2_NETLIST = """module tt_um_tiny2(input clk, input a, input en, output y, output z, output w);
 wire q0, qn0, div, g;
 gf180mcu_fd_sc_mcu7t5v0__dffq_1 f0(.D(a), .CLK(clk), .Q(q0));
 gf180mcu_fd_sc_mcu7t5v0__dffq_1 f1(.D(q0), .CLK(clk), .Q(y));
 gf180mcu_fd_sc_mcu7t5v0__dffq_1 fd(.D(qn0), .CLK(clk), .Q(div));
 gf180mcu_fd_sc_mcu7t5v0__inv_1 i0(.I(div), .ZN(qn0));
 gf180mcu_fd_sc_mcu7t5v0__dffq_1 f2(.D(z), .CLK(div), .Q(z));
 gf180mcu_fd_sc_mcu7t5v0__and2_1 ga(.A1(clk), .A2(en), .Z(g));
 gf180mcu_fd_sc_mcu7t5v0__dffq_1 f3(.D(q0), .CLK(g), .Q(w));
endmodule
"""
TINY2_SPEF = (TINY_SPEF.split("*D_NET")[0].replace("tt_um_tiny", "tt_um_tiny2")
              + "*D_NET q0 0.001\n*CONN\n*I f0:Q O\n*I f1:D I\n*END\n")


def tiny2_sdc(period=20, waveform="", source="clk", generated=True,
              en_delay=15, outputs="y w z"):
    return (f"create_clock -name clk -period {period} {waveform}[get_ports clk]\n"
            + (f"create_generated_clock -name div -source [get_ports {source}] "
               "-divide_by 2 [get_pins fd/Q]\n" if generated else "")
            + "set_input_delay 1 -clock clk [get_ports a]\n"
            f"set_input_delay {en_delay} -clock clk [get_ports en]\n"
            f"set_output_delay 0 -clock clk [get_ports {{{outputs}}}]\n")


@pytest.mark.slow
@pytest.mark.parametrize("sdc,setup,signoff", [
    # known-clean: a /2 divider with its generated clock, a gated clock
    # whose enable settles while the clock is low.
    (tiny2_sdc(), {}, {}),
    # #70: the divider's create_generated_clock forgotten
    (tiny2_sdc(generated=False), {"unclocked_register": ["f2/CLK"]}, {}),
    # #70: the generated clock keyed on a source that reaches nothing
    (tiny2_sdc(source="en"), {"generated_clock_unreachable": ["div"]}, {}),
    # #70: an output with no output delay
    (tiny2_sdc(outputs="y w"), {"unconstrained_endpoint": ["z"]}, {}),
    # #72: 0.3 ns high phase, setup/hold still met
    (tiny2_sdc(waveform="-waveform {0 0.3} "), {},
     {"min_pulse_width": "f0/CLK (high)"}),
    # #72: period under dffq_1's liberty min_period (1.54 ns at tt)
    (tiny2_sdc(period=1.52, en_delay=1.0), {}, {"min_period": "f0/CLK"}),
    # #72: the clock gate's enable changes while the clock is high
    (tiny2_sdc(en_delay=0), {}, {"clock_gating_hold": "gated clock (slack"}),
])
def test_real_opensta_catches_check_setup_and_signoff_faults(
        tmp_path, sdc, setup, signoff):
    corner = "nom_tt_025C_3v30"
    final = tmp_path / "final"
    for sub in ("nl", "sdc", "spef/nom"):
        (final / sub).mkdir(parents=True)
    (final / "nl" / "tt_um_tiny2.nl.v").write_text(TINY2_NETLIST, encoding="utf-8")
    (final / "sdc" / "t.sdc").write_text(sdc, encoding="utf-8")
    (final / "spef" / "nom" / "tt_um_tiny2.nom.spef").write_text(
        TINY2_SPEF, encoding="utf-8")
    r = check_timing.run_corner(final, "tt_um_tiny2", corner,
                                check_timing._pdk_root(), tmp_path,
                                final / "sdc" / "t.sdc", "")
    for kind, items in setup.items():
        assert set(items) <= set(r["check_setup"].get(kind, [])), r
    if not setup:
        assert r["check_setup"] == {}, r
    for section in check_timing.SIGNOFF_SECTIONS:
        if section in signoff:
            assert any(i.startswith(signoff[section])
                       for i in r["signoff"][section]), r
        else:
            assert r["signoff"][section] == [], (section, r)
    if not setup and not signoff:
        assert r["setup_ws"] > 0 and r["hold_ws"] > 0, r
        assert check_timing.signoff_violations(r, "tt_um_tiny2", []) == []


def _tiny2_corner(tmp_path, sdc, name="t"):
    final = tmp_path / name / "final"
    for sub in ("nl", "sdc", "spef/nom"):
        (final / sub).mkdir(parents=True)
    (final / "nl" / "tt_um_tiny2.nl.v").write_text(TINY2_NETLIST, encoding="utf-8")
    (final / "sdc" / "t.sdc").write_text(sdc, encoding="utf-8")
    (final / "spef" / "nom" / "tt_um_tiny2.nom.spef").write_text(
        TINY2_SPEF, encoding="utf-8")
    return check_timing.run_corner(final, "tt_um_tiny2", "nom_tt_025C_3v30",
                                   check_timing._pdk_root(), tmp_path / name,
                                   final / "sdc" / "t.sdc", "")


@pytest.mark.slow
def test_real_opensta_propagates_an_sdc_with_no_propagation_line(tmp_path):
    # #145: read_current_sdc's fallback - no set_/unset_propagated_clock in
    # the SDC means every clock is propagated, so the divider's and the
    # clock gate's insertion delay shows in hold slack exactly as with an
    # explicit set_propagated_clock, and not as with the clocks ideal.
    plain = _tiny2_corner(tmp_path, tiny2_sdc(), "plain")
    prop = _tiny2_corner(
        tmp_path, tiny2_sdc() + "set_propagated_clock [all_clocks]\n", "prop")
    ideal = _tiny2_corner(
        tmp_path, tiny2_sdc() + "unset_propagated_clock [all_clocks]\n", "ideal")
    assert plain["ideal_clocks"] == [] and prop["ideal_clocks"] == [], plain
    assert plain["hold_ws"] == prop["hold_ws"], (plain, prop)
    assert plain["hold_ws"] != ideal["hold_ws"], (plain, ideal)
    assert check_timing.signoff_violations(plain, "tt_um_tiny2", []) == []


@pytest.mark.slow
def test_real_opensta_flags_an_ideal_clock_after_cts(tmp_path):
    # #145: an SDC that leaves its clocks ideal is timed without skew
    r = _tiny2_corner(tmp_path,
                      tiny2_sdc() + "unset_propagated_clock [all_clocks]\n")
    assert sorted(r["ideal_clocks"]) == ["clk", "div"], r
    found = [v for v in check_timing.signoff_violations(r, "tt_um_tiny2", [])
             if v["kind"] == "ideal_clock"]
    assert len(found) == 1 and "clk" in found[0]["msg"], found


@pytest.mark.slow
def test_real_opensta_skips_a_virtual_clock(tmp_path):
    # #145: a virtual IO clock has no source pin and is ideal on purpose
    r = _tiny2_corner(tmp_path, tiny2_sdc()
                      + "create_clock -name v -period 10\n"
                      + "set_propagated_clock [get_clocks {clk div}]\n")
    assert r["ideal_clocks"] == [], r
    assert not [v for v in check_timing.signoff_violations(r, "tt_um_tiny2", [])
                if v["kind"] == "ideal_clock"]


def test_parse_ideal_clocks_needs_its_closing_marker():
    text = ("chipflow_ideal_clocks_begin\nchipflow_ideal_clock clk\n"
            "chipflow_ideal_clock div\nchipflow_ideal_clocks_end\n")
    assert check_timing.parse_ideal_clocks(text) == ["clk", "div"]
    with pytest.raises(check_timing.CheckError):
        check_timing.parse_ideal_clocks(text.replace(
            "chipflow_ideal_clocks_end\n", ""))


def test_an_ideal_clock_fails_the_gate(tmp_path, monkeypatch, capsys):
    out_text = CLEAN_COUNTS.replace(
        "chipflow_ideal_clocks_end",
        "chipflow_ideal_clock clk\nchipflow_ideal_clocks_end")
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      "worst slack max 7.97\nworst slack min 2.23\n" + out_text)
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == ["ideal_clock"]
    assert out["violations"][0]["refs"] == ["clk"]


# #195: one flop with an asynchronous active-low reset straight from a pad,
# as counter8 is with its reset synchroniser removed.
TINY3_NETLIST = """module tt_um_tiny3(input clk, input rst_n, input a, output y);
 gf180mcu_fd_sc_mcu7t5v0__dffrnq_1 f0(.D(a), .RN(rst_n), .CLK(clk), .Q(y));
endmodule
"""
TINY3_SPEF = (TINY_SPEF.split("*D_NET")[0].replace("tt_um_tiny", "tt_um_tiny3")
              + "*D_NET y 0.001\n*CONN\n*I f0:Q O\n*P y O\n*END\n")
TINY3_SDC = """create_clock -name clk -period 20 [get_ports clk]
set_input_delay 1 -clock clk [get_ports a]
set_output_delay 0 -clock clk [get_ports y]
"""


@pytest.mark.slow
@pytest.mark.parametrize("rst_delay,section", [
    # known-clean: the reset releases 1 ns into the cycle
    ("set_input_delay 1 -clock clk [get_ports rst_n]\n", None),
    # released 21 ns into a 20 ns cycle: past the next edge's recovery time
    ("set_input_delay 21 -clock clk [get_ports rst_n]\n", "recovery"),
    # released 1 ns before the edge that launched it: inside removal time
    ("set_input_delay -max 1 -clock clk [get_ports rst_n]\n"
     "set_input_delay -min -1 -clock clk [get_ports rst_n]\n", "removal"),
])
def test_real_opensta_names_recovery_and_removal(tmp_path, rst_delay, section):
    """A recovery/removal miss is named as such, and the worst setup/hold
    slack stays the data paths' own - before #195 OpenSTA's worst slack
    folded the recovery path in and the gate called it a setup violation."""
    corner = "nom_tt_025C_3v30"
    final = tmp_path / "final"
    for sub in ("nl", "sdc", "spef/nom"):
        (final / sub).mkdir(parents=True)
    (final / "nl" / "tt_um_tiny3.nl.v").write_text(TINY3_NETLIST, encoding="utf-8")
    (final / "sdc" / "t.sdc").write_text(TINY3_SDC + rst_delay, encoding="utf-8")
    (final / "spef" / "nom" / "tt_um_tiny3.nom.spef").write_text(
        TINY3_SPEF, encoding="utf-8")
    r = check_timing.run_corner(final, "tt_um_tiny3", corner,
                                check_timing._pdk_root(), tmp_path,
                                final / "sdc" / "t.sdc", "")
    assert r["setup_ws"] > 0 and r["hold_ws"] > 0, r
    for name in check_timing.SIGNOFF_SECTIONS:
        if name == section:
            assert [i.split()[0] for i in r["signoff"][name]] == ["f0"], r
        else:
            assert r["signoff"][name] == [], (name, r)
    kinds = {v["kind"] for v in
             check_timing.signoff_violations(r, "tt_um_tiny3", [])}
    assert kinds == ({f"{section}_violation"} if section else set()), kinds


# --- #73: clock uncertainty from a declared jitter budget -----------------

import clock_budget  # noqa: E402
import speclib  # noqa: E402


def test_budget_known_answer_is_the_plls_hand_derivation():
    """#73's known answer: 12 ps rms over 2 correlated cycles at 7 sigma is
    0.168 ns (0.17 ns); random cycle-to-cycle jitter grows as sqrt(N)."""
    assert clock_budget.required_uncertainty_ns(12, 2) == pytest.approx(0.168)
    assert clock_budget.required_uncertainty_ns(
        12, 2, "random") == pytest.approx(0.084 * 2 ** 0.5)
    assert clock_budget.required_uncertainty_ns(50) == pytest.approx(0.35)
    assert clock_budget.required_uncertainty_ns(10, 1, sigma=3) == pytest.approx(0.03)


@pytest.mark.parametrize("jitter,kind", [
    ({"clk": {"ps_rms": 0}}, "clock_jitter_bad_entry"),
    ({"clk": {"ps_rms": 5, "cycles": 0}}, "clock_jitter_bad_entry"),
    ({"clk": {"ps_rms": 5, "cycles": 1.5}}, "clock_jitter_bad_entry"),
    ({"clk": {"ps_rms": 5, "accumulation": "linear"}}, "clock_jitter_bad_entry"),
    ({"clk": {"ps_rms": 5, "sigma": -1}}, "clock_jitter_bad_entry"),
    ({"clk": {"ps_rms": 5, "jitter_ps": 1}}, "clock_jitter_bad_entry"),
    ({"clk": 5}, "clock_jitter_bad_entry"),
    ([], "clock_jitter_not_a_mapping"),
    ({"clk": {"ps_rms": 5, "source": "analog/jitter.json"}},
     "clock_jitter_bad_source"),
    ({"clk": {"ps_rms": 5, "source": "spec/jitter/../spec.yaml"}},
     "clock_jitter_bad_source"),
    ({"clk": {"ps_rms": 5, "source": "spec/jitter"}}, "clock_jitter_bad_source"),
])
def test_spec_lint_names_a_bad_jitter_budget(jitter, kind):
    spec = {"top": "x", "requirements": [],
            "clock": {"period_ns": 20, "domains": ["clk"], "jitter": jitter}}
    assert kind in {v["kind"] for v in speclib.lint_spec(spec)}


def test_spec_lint_takes_a_good_jitter_budget():
    spec = {"top": "x", "requirements": [],
            "clock": {"period_ns": 20, "domains": ["clk"], "jitter": {
                "clk_pre": {"ps_rms": 12, "cycles": 2, "sigma": 7,
                            "accumulation": "correlated",
                            "source": "spec/jitter/vco.json"}}}}
    assert not [v for v in speclib.lint_spec(spec)
                if v["kind"].startswith("clock_")]


def test_parse_clock_uncertainty_reads_write_sdcs_forms():
    """The forms OpenSTA 3.1.0's write_sdc prints (see the slow real-tool
    test): a bare clock name, -setup/-hold splits, inter-clock lines that
    take precedence over the clock's own value, and pin/port values."""
    text = ("chipflow_clock_uncertainty_begin\n"
            "chipflow_clock clk\nchipflow_clock vco_out\nchipflow_clock div\n"
            "chipflow_clock clk/div\nchipflow_clock bus[0]\n"
            "set_clock_uncertainty -setup 0.2000 clk\n"
            "set_clock_uncertainty -hold 0.9000 clk\n"
            "set_clock_uncertainty 0.2500 vco_out\n"
            "set_clock_uncertainty 0.3000 clk/div\n"
            "set_clock_uncertainty 0.3000 bus[0]\n"
            "set_clock_uncertainty 0.4000 div\n"
            "set_clock_uncertainty -rise_from [get_clocks {vco_out}] "
            "-rise_to [get_clocks {div}]  -setup 0.1000\n"
            "set_clock_uncertainty -fall_from [get_clocks {vco_out}] "
            "-fall_to [get_clocks {div}]  -hold 0.0000\n"
            "set_clock_uncertainty 0.0100 [get_ports {clk}]\n"
            "set_clock_uncertainty -hold 0.0000 [get_pins {u1/CLK}]\n"
            "chipflow_clock_uncertainty_end\n")
    clocks, pins, via = check_timing.parse_clock_uncertainty(text)
    assert clocks == {"clk": 0.2, "vco_out": 0.1, "div": 0.1,
                      "clk/div": 0.3, "bus[0]": 0.3}
    assert pins == [("clk", 0.01)]
    assert via == ["div", "vco_out"]
    with pytest.raises(check_timing.CheckError):
        check_timing.parse_clock_uncertainty(
            text.replace("chipflow_clock_uncertainty_end\n", ""))


def test_inter_clock_value_on_a_clock_with_none_of_its_own_counts_zero():
    text = ("chipflow_clock_uncertainty_begin\nchipflow_clock a\n"
            "chipflow_clock b\n"
            "set_clock_uncertainty -from [get_clocks {a}] -to "
            "[get_clocks {b}] -setup 0.5000\n"
            "chipflow_clock_uncertainty_end\n")
    assert check_timing.parse_clock_uncertainty(text)[0] == {"a": 0.0, "b": 0.0}


def test_uncertainty_compare_rounds_to_write_sdcs_four_places():
    assert not check_timing._below(0.1680, 12 * 7 * 2 / 1000.0)
    assert check_timing._below(0.1679, 0.168)
    # a need of 0.16804 ns rounds up to 0.1681, not down to 0.1680
    assert check_timing._below(0.1680, 0.16804)


def test_a_pin_uncertainty_under_the_budget_fails(tmp_path, monkeypatch, capsys):
    sta = _clean_sta().replace(
        "set_clock_uncertainty 0.2500 clk\n",
        "set_clock_uncertainty 0.4000 clk\n"
        "set_clock_uncertainty 0.0100 [get_ports {clk}]\n")
    code, out = _gate(tmp_path, monkeypatch, capsys, sta, _jitter_spec(30))
    assert code == 1, out
    assert [(v["kind"], v["refs"]) for v in out["violations"]] == [
        ("clock_uncertainty_below_budget", ["clk"])]
    assert "pin/port" in out["violations"][0]["msg"]


def _jitter_spec(ps_rms, clock="clk", extra=""):
    return (f"clock: {{period_ns: 20, domains: [clk], jitter: "
            f"{{{clock}: {{ps_rms: {ps_rms}{extra}}}}}}}\n")


def _clean_sta():
    return "worst slack max 7.97\nworst slack min 2.23\n" + CLEAN_COUNTS


def test_uncertainty_below_the_jitter_budget_fails(tmp_path, monkeypatch, capsys):
    """#73's planted fault, faked: 50 ps rms at 7 sigma needs 0.35 ns and
    the SDC applies LibreLane's 0.25 ns - with every slack positive."""
    code, out = _gate(tmp_path, monkeypatch, capsys, _clean_sta(),
                      _jitter_spec(50))
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == [
        "clock_uncertainty_below_budget"]
    v = out["violations"][0]
    assert v["refs"] == ["clk"] and "0.3500" in v["msg"] and "0.2500" in v["msg"]
    assert out["clock_budgets"]["clk"]["required_ns"] == 0.35


def test_uncertainty_covering_the_budget_passes(tmp_path, monkeypatch, capsys):
    # 30 ps rms x 7 = 0.21 ns, under the 0.25 ns applied
    code, out = _gate(tmp_path, monkeypatch, capsys, _clean_sta(),
                      _jitter_spec(30))
    assert code == 0, out
    corner = next(iter(out["corners"].values()))
    assert corner["clock_uncertainty_ns"] == {"clk": 0.25}


def test_no_jitter_declared_keeps_the_generic_uncertainty(tmp_path, monkeypatch, capsys):
    sta = _clean_sta().replace("set_clock_uncertainty 0.2500 clk\n", "")
    code, out = _gate(tmp_path, monkeypatch, capsys, sta)
    assert code == 0, out
    assert "clock_budgets" not in out


def test_a_clock_with_no_uncertainty_counts_zero(tmp_path, monkeypatch, capsys):
    sta = _clean_sta().replace("set_clock_uncertainty 0.2500 clk\n", "")
    code, out = _gate(tmp_path, monkeypatch, capsys, sta, _jitter_spec(1))
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == [
        "clock_uncertainty_below_budget"]


def test_a_budget_on_a_clock_the_sdc_never_makes_fails(tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys, _clean_sta(),
                      _jitter_spec(1, clock="clk_pre"))
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == [
        "clock_jitter_unknown_clock"]


def test_a_missing_jitter_source_fails(tmp_path, monkeypatch, capsys):
    extra = ", source: spec/jitter/vco.json"
    code, out = _gate(tmp_path, monkeypatch, capsys, _clean_sta(),
                      _jitter_spec(1, extra=extra))
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == [
        "clock_jitter_source_missing"]


VCO_SOURCE = ('{"clock": "clk", "corners": {"tt": {"ps_rms": 5.1}, '
              '"ss": {"ps_rms": 7.65}}}')


def _sourced(tmp_path, monkeypatch, capsys, ps_rms, source_text):
    rel = "spec/jitter/vco.json"
    return _gate(tmp_path, monkeypatch, capsys, _clean_sta(),
                 _jitter_spec(ps_rms, extra=f", source: {rel}"),
                 files={rel: source_text})


def test_a_budget_below_its_jitter_source_fails(tmp_path, monkeypatch,
                                                capsys):
    """#535: 2.5 ps rms declared against a source whose worst corner
    measures 7.65 - the SDC's 0.25 ns covers 2.5 at 7 sigma, so only
    the budget's own evidence catches it."""
    code, out = _sourced(tmp_path, monkeypatch, capsys, 2.5, VCO_SOURCE)
    assert code == 1, out
    assert [(v["kind"], v["refs"]) for v in out["violations"]] == [
        ("clock_jitter_below_source", ["clk", "spec/jitter/vco.json"])]
    msg = out["violations"][0]["msg"]
    assert "2.5" in msg and "7.65" in msg, msg


def test_a_budget_at_or_above_its_jitter_source_passes(tmp_path,
                                                       monkeypatch, capsys):
    # 8 ps x 7 sigma = 0.056 ns, under the SDC's 0.25 ns
    code, out = _sourced(tmp_path, monkeypatch, capsys, 8, VCO_SOURCE)
    assert code == 0, out
    assert out["violations"] == []


def test_a_flat_ps_rms_source_is_its_figure(tmp_path, monkeypatch, capsys):
    code, out = _sourced(tmp_path, monkeypatch, capsys, 3,
                         '{"ps_rms": 4}')
    assert [v["kind"] for v in out["violations"]] == [
        "clock_jitter_below_source"]


@pytest.mark.parametrize("text", [
    '{"clock": "clk", "note": "no figure"}',
    '{"corners": {"tt": {"rms": 5}}}',
    '{"ps_rms": 0}',
    '{"ps_rms": true}',
    '{"corners": {}}',
    'not json',
    '[5.1]',
])
def test_a_jitter_source_with_no_figure_fails(tmp_path, monkeypatch, capsys,
                                              text):
    code, out = _sourced(tmp_path, monkeypatch, capsys, 2.5, text)
    assert code == 1, out
    assert [(v["kind"], v["refs"]) for v in out["violations"]] == [
        ("clock_jitter_source_unreadable",
         ["clk", "spec/jitter/vco.json"])]


def test_a_bad_jitter_budget_refuses(tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys, _clean_sta(),
                      _jitter_spec(-3))
    assert code == 2, out
    assert "clock_jitter_bad_entry" in out["error"]


def test_uncertainty_read_back_missing_refuses(tmp_path, monkeypatch, capsys):
    sta = _clean_sta().replace("chipflow_clock_uncertainty_end\n", "")
    code, out = _gate(tmp_path, monkeypatch, capsys, sta)
    assert code == 2, out
    assert check_timing.UNCERTAINTY_END in out["error"]


@pytest.mark.slow
@pytest.mark.parametrize("extra_sdc,want,pins", [
    ("", {"clk": None}, []),
    ("set_clock_uncertainty 0.25 [get_clocks clk]\n", {"clk": 0.25}, []),
    ("set_clock_uncertainty 0.25 [get_clocks clk]\n"
     "set_clock_uncertainty -setup 0.4 [get_clocks clk]\n"
     "set_clock_uncertainty -hold 0.1 [get_clocks clk]\n", {"clk": 0.4}, []),
    # an inter-clock value overrides the clock's own in OpenSTA
    ("set_clock_uncertainty 0.4 [get_clocks clk]\n"
     "set_clock_uncertainty -from [get_clocks clk] -to [get_clocks clk] "
     "-setup 0.0\n", {"clk": 0.0}, []),
    ("set_clock_uncertainty 0.4 [get_clocks clk]\n"
     "set_clock_uncertainty 0.01 [get_ports clk]\n", {"clk": 0.4},
     [("clk", 0.01)]),
    # the SDC's own units do not leak into the ns read-back
    ("set_cmd_units -time ps\nset_clock_uncertainty 400 [get_clocks clk]\n",
     {"clk": 0.4}, []),
    ("create_generated_clock -name {clk/div} -source [get_ports clk] "
     "-divide_by 2 [get_ports a]\n"
     "set_clock_uncertainty 0.3 [get_clocks clk/div]\n"
     "set_clock_uncertainty 0.2 [get_clocks clk]\n",
     {"clk": 0.2, "clk/div": 0.3}, []),
])
def test_real_opensta_reads_back_each_clocks_uncertainty(tmp_path, extra_sdc,
                                                         want, pins):
    """Real OpenSTA: the read-back gives the setup uncertainty the SDC left
    on each clock (none, one value for both sides, a later -setup
    overriding it, an inter-clock value taking precedence, a generated
    clock, ps command units) and any pin/port value."""
    final = tmp_path / "final"
    for sub in ("nl", "sdc", "spef/nom"):
        (final / sub).mkdir(parents=True)
    (final / "nl" / "tt_um_tiny.nl.v").write_text(TINY_NETLIST, encoding="utf-8")
    (final / "sdc" / "tt_um_tiny.sdc").write_text(TINY_SDC + extra_sdc, encoding="utf-8")
    (final / "spef" / "nom" / "tt_um_tiny.nom.spef").write_text(TINY_SPEF, encoding="utf-8")
    r = check_timing.run_corner(final, "tt_um_tiny", "nom_tt_025C_3v30",
                                check_timing._pdk_root(), tmp_path,
                                final / "sdc" / "tt_um_tiny.sdc", "")
    assert r["clock_uncertainty"] == want, r
    assert r["pin_uncertainty"] == pins, r
    # with ps units the slack line must still read in ns
    assert 1.0 < r["setup_ws"] < 100.0, r


# --- the crosstalk (Miller) bound, #76 ---------------------------------------

def _si_section(setup, hold, paths=""):
    return (f"chipflow_si_bound_begin\nworst slack max {setup}\n"
            f"worst slack min {hold}\n{paths}chipflow_si_bound_end\n")


# the clean signoff sections with a crosstalk bound of our own in place of
# CLEAN_UNCERTAINTY's clean one
SIGNOFF_NO_SI = CLEAN_COUNTS.partition("chipflow_si_bound_begin")[0]


def test_parse_si_bound_reads_slacks_and_named_paths():
    si = check_timing.parse_si_bound(_si_section(
        -0.3, 0.84, "chipflow_si_path max -0.304469 b -> f2/D\n"
                    "chipflow_si_path max -0.216769 f0/CLK -> f1/D\n"))
    assert si["max"] == -0.3 and si["min"] == 0.84
    assert si["paths"]["max"] == [(-0.304469, "b", "f2/D"),
                                  (-0.216769, "f0/CLK", "f1/D")]
    assert si["paths"]["min"] == []


@pytest.mark.parametrize("text", [
    "worst slack max 1\nworst slack min 1\n",              # no section
    "chipflow_si_bound_begin\nworst slack max 1\n",         # died half-way
    "chipflow_si_bound_begin\nchipflow_si_bound_end\n",     # no slack lines
])
def test_parse_si_bound_without_a_whole_section_refuses(text):
    with pytest.raises(check_timing.CheckError):
        check_timing.parse_si_bound(text)


def test_the_bound_never_stands_in_for_the_plain_slack(tmp_path, monkeypatch,
                                                      capsys):
    # the bound's own worst-slack lines come after the plain ones: a
    # negative bound is not a setup_violation, and the plain slack is the
    # one recorded
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      "worst slack max 1.90\nworst slack min 0.84\n"
                      + SIGNOFF_NO_SI + _si_section(-0.30, 0.10, (
                          "chipflow_si_path max -0.304469 b -> f2/D\n")))
    corner = out["corners"]["nom_tt_025C_3v30"]
    assert corner["setup_ws"] == 1.90 and corner["hold_ws"] == 0.84, corner
    assert corner["si_bound_setup_ws"] == -0.30, corner
    assert corner["si_bound_hold_ws"] == 0.10, corner
    kinds = [v["kind"] for v in out["violations"]]
    assert kinds == ["si_bound_violation"], out
    v = out["violations"][0]
    # an error by default since #476 (gates.yaml's si_bound): gate.py's
    # fail_severities [error] counts it
    assert v["severity"] == "error", v
    assert v["refs"] == ["f2/D"] and "b -> f2/D" in v["msg"], v
    assert "Miller factor 2" in v["msg"] and "1.9000ns" in v["msg"], v
    assert out["si_bound"] == {"severity": "error", "waived": {},
                               "setup_factor": 2.0, "hold_factor": 0.0}, out
    assert corner["si_bound_waived_hit"] == [], corner
    assert code == 1


def _gates_with_si(tmp_path, value):
    text = (check_timing.GATES_YAML.read_text(encoding="utf-8")
            .replace("si_bound: error", f"si_bound: {value}"))
    path = tmp_path / "gates.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_shipped_gates_yaml_makes_the_bound_an_error():
    assert check_timing.si_bound_severity() == "error"


def test_si_bound_warning_in_gates_yaml_keeps_a_negative_bound_a_warning(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(check_timing, "GATES_YAML",
                        _gates_with_si(tmp_path, "warning"))
    _, out = _gate(tmp_path, monkeypatch, capsys,
                   "worst slack max 1.90\nworst slack min 0.84\n"
                   + SIGNOFF_NO_SI + _si_section(-0.30, 0.10, (
                       "chipflow_si_path max -0.30 b -> f2/D\n")))
    [v] = out["violations"]
    assert v["kind"] == "si_bound_violation" and v["severity"] == "warning"


def test_a_negative_hold_bound_is_an_error_by_default(
        tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      "worst slack max 1.90\nworst slack min 0.05\n"
                      + SIGNOFF_NO_SI + _si_section(1.20, -0.02, (
                          "chipflow_si_path min -0.02 f0/CLK -> f1/D\n")))
    assert code == 1, out
    [v] = out["violations"]
    assert v["kind"] == "si_bound_violation" and v["severity"] == "error", v
    assert "hold" in v["msg"] and "Miller factor 0" in v["msg"], v


SI_TWO_PATHS = _si_section(-0.30, 0.10, (
    "chipflow_si_path max -0.30 b -> f2/D\n"
    "chipflow_si_path max -0.10 f0/CLK -> f1/D\n"))


def test_si_bound_waived_excuses_only_the_named_endpoints(
        tmp_path, monkeypatch, capsys):
    # #476: a waiver with a reason on f2/D leaves f1/D failing
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      "worst slack max 1.90\nworst slack min 0.84\n"
                      + SIGNOFF_NO_SI + SI_TWO_PATHS,
                      "timing: {si_bound_waived: "
                      "{f2/D: 'scan input, timed at 1/4 speed'}}\n")
    assert code == 1, out
    [v] = out["violations"]
    assert v["kind"] == "si_bound_violation" and v["severity"] == "error", v
    assert v["refs"] == ["f1/D"] and "f2/D" not in v["msg"], v
    assert out["corners"]["nom_tt_025C_3v30"]["si_bound_waived_hit"] == [
        "f2/D"], out


def test_si_bound_waived_on_every_failing_endpoint_passes(
        tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      "worst slack max 1.90\nworst slack min 0.84\n"
                      + SIGNOFF_NO_SI + SI_TWO_PATHS,
                      "timing:\n  si_bound_waived:\n"
                      "    f2/D: scan input, timed at 1/4 speed\n"
                      "    f1/D: shielded by hand, see spec.md\n")
    assert code == 0 and out["violations"] == [], out
    assert out["si_bound"]["waived"] == {
        "f2/D": "scan input, timed at 1/4 speed",
        "f1/D": "shielded by hand, see spec.md"}, out
    assert out["corners"]["nom_tt_025C_3v30"]["si_bound_waived_hit"] == [
        "f1/D", "f2/D"], out


def test_a_negative_bound_with_no_named_path_is_never_waived(
        tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      "worst slack max 1.90\nworst slack min 0.84\n"
                      + SIGNOFF_NO_SI + _si_section(-0.30, 0.10),
                      "timing: {si_bound_waived: {f2/D: reason}}\n")
    assert code == 1, out
    [v] = out["violations"]
    assert v["kind"] == "si_bound_violation", v


@pytest.mark.parametrize("waived", [
    "{f2/D: ''}", "{f2/D: '  '}", "{f2/D: null}", "[f2/D]", "f2/D"])
def test_a_si_bound_waiver_without_a_reason_refuses(
        tmp_path, monkeypatch, capsys, waived):
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      "worst slack max 1.90\nworst slack min 0.84\n"
                      + SIGNOFF_NO_SI + SI_TWO_PATHS,
                      f"timing: {{si_bound_waived: {waived}}}\n")
    assert code == 2 and "si_bound_waived" in out["error"], out


def test_spec_lint_refuses_a_si_bound_waiver_without_a_reason():
    import speclib
    base = {"top": "t", "requirements": [], "ports": {}}
    kinds = lambda spec: {f["kind"] for f in speclib.lint_spec(spec)}
    assert "bad_si_bound_waived" in kinds(
        {**base, "timing": {"si_bound_waived": {"f2/D": ""}}})
    assert "bad_si_bound_waived" not in kinds(
        {**base, "timing": {"si_bound_waived": {"f2/D": "why"}}})


def test_the_bound_lists_every_failing_endpoint_not_just_the_shown_ones():
    # a waiver can only be judged against the whole failing list
    tcl = check_timing.si_bound_tcl(Path("x.spef"))
    assert f"-group_path_count {check_timing.SI_LIST_PATHS} " in tcl
    assert check_timing.SI_LIST_PATHS > 10000


def test_a_bad_si_bound_value_refuses(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(check_timing, "GATES_YAML",
                        _gates_with_si(tmp_path, "fatal"))
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      "worst slack max 1\nworst slack min 1\n" + CLEAN_COUNTS)
    assert code == 2 and "si_bound" in out["error"], out


def test_a_missing_bound_section_refuses(tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      "worst slack max 1\nworst slack min 1\n" + SIGNOFF_NO_SI)
    assert code == 2 and check_timing.SI_BEGIN in out["error"], out


def test_each_corner_rereads_its_spef_at_the_miller_factors(
        tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      "worst slack max 1\nworst slack min 1\n" + CLEAN_COUNTS)
    assert code == 0, out
    ws = tmp_path / "ws"
    [tcl] = _sta_scripts(ws).values()
    plain, _, si = tcl.partition(check_timing.SI_BEGIN)
    spef = "tt_um_counter8.nom.spef"
    assert f"read_spef {ws}" in plain and spef in plain
    assert ("read_spef -max -keep_capacitive_coupling "
            "-coupling_reduction_factor 2.0 ") in si
    assert ("read_spef -min -keep_capacitive_coupling "
            "-coupling_reduction_factor 0.0 ") in si


# one victim (q0, f0 -> f1) and one aggressor (agg, b -> f2) coupled by
# `cc` pF; each also has 1 fF to ground and 10 ohm of wire
SI_NETLIST = """module tt_um_si(input clk, input a, input b, output y, output z);
 wire q0, agg;
 gf180mcu_fd_sc_mcu7t5v0__dffq_1 f0(.D(a), .CLK(clk), .Q(q0));
 gf180mcu_fd_sc_mcu7t5v0__dffq_1 f1(.D(q0), .CLK(clk), .Q(y));
 gf180mcu_fd_sc_mcu7t5v0__inv_1 i0(.I(b), .ZN(agg));
 gf180mcu_fd_sc_mcu7t5v0__dffq_1 f2(.D(agg), .CLK(clk), .Q(z));
endmodule
"""


def si_spef(cc):
    head = TINY_SPEF.split("*D_NET")[0].replace("tt_um_tiny", "tt_um_si")
    return head + "".join(
        f"*D_NET {net} {0.001 + cc}\n*CONN\n*I {drv} O\n*I {load} I\n*CAP\n"
        f"1 {drv} 0.001\n" + (f"2 {drv} {other} {cc}\n" if cc else "")
        + f"*RES\n1 {drv} {load} 10\n*END\n\n"
        for net, drv, load, other in (("q0", "f0:Q", "f1:D", "i0:ZN"),
                                      ("agg", "i0:ZN", "f2:D", "f0:Q")))


def _si_corner(tmp_path, cc, period, name, in_delay=1, out_delay=0):
    final = tmp_path / name / "final"
    for sub in ("nl", "sdc", "spef/nom"):
        (final / sub).mkdir(parents=True)
    (final / "nl" / "tt_um_si.nl.v").write_text(SI_NETLIST, encoding="utf-8")
    (final / "sdc" / "t.sdc").write_text(
        f"create_clock -name clk -period {period} [get_ports clk]\n"
        f"set_input_delay {in_delay} -clock clk [get_ports {{a b}}]\n"
        f"set_output_delay {out_delay} -clock clk [get_ports {{y z}}]\n"
        "set_propagated_clock [all_clocks]\n", encoding="utf-8")
    (final / "spef" / "nom" / "tt_um_si.nom.spef").write_text(
        si_spef(cc), encoding="utf-8")
    return check_timing.run_corner(final, "tt_um_si", "nom_tt_025C_3v30",
                                   check_timing._pdk_root(), tmp_path / name,
                                   final / "sdc" / "t.sdc", "")


@pytest.mark.slow
def test_real_opensta_bound_is_monotone_and_catches_a_planted_coupling(
        tmp_path):
    # no coupling cap at all: the bound is the plain slack
    none = _si_corner(tmp_path, 0, 6.0, "none")
    assert none["si_setup_ws"] == none["setup_ws"], none
    assert none["si_hold_ws"] == none["hold_ws"], none
    # 0.2 pF between victim and aggressor: plain setup slack positive, the
    # factor-2 bound negative, the factor-0 hold bound no better than plain
    r = _si_corner(tmp_path, 0.2, 6.0, "planted")
    assert r["setup_ws"] > 0 and r["hold_ws"] > 0, r
    assert r["si_setup_ws"] < 0 <= r["setup_ws"], r
    assert r["si_hold_ws"] <= r["hold_ws"], r
    ends = {end for _, _, end in r["si_paths"]["max"]}
    assert "f1/D" in ends, r          # the planted victim, named
    [v] = check_timing.si_bound_violations(r, "tt_um_si", "error")
    assert "f1/D" in v["msg"] and v["severity"] == "error", v
    # #476: every failing endpoint waived with a reason, the side passes
    assert check_timing.si_bound_violations(
        r, "tt_um_si", "error", {end: "test" for end in ends}) == []
    # the hold side on its own: inputs arriving late and outputs with hold
    # margin to spare, so f1/D (the coupled victim) is the worst hold path
    # and dropping its coupling cap (factor 0) must lower the worst hold
    # slack itself
    late = _si_corner(tmp_path, 0.2, 20.0, "late", in_delay=5, out_delay=5)
    assert late["si_hold_ws"] < late["hold_ws"], late
    # monotone in the coupling: more cap, a lower bound
    bigger = _si_corner(tmp_path, 0.4, 6.0, "bigger")
    assert bigger["si_setup_ws"] < r["si_setup_ws"], (bigger, r)


# ---------------------------------------- second-extractor cross-check (#77)

import pexlib  # noqa: E402

XC_NETS = [f"n{i}" for i in range(6)]
XC_TECH_LEF = ("LAYER Via1\n  TYPE CUT ;\n  RESISTANCE 4.5 ;\nEND Via1\n"
               "VIA Via1_HV DEFAULT\n  RESISTANCE 4.5 ;\nEND Via1_HV\n")


def _xc_spef(halve=()):
    """A nom SPEF for XC_NETS: n<i> at 4+i fF and 20 ohm, the nets in
    `halve` at half their C."""
    out = ("*SPEF \"IEEE 1481-1998\"\n*C_UNIT 1 FF\n*R_UNIT 1 OHM\n")
    for i, n in enumerate(XC_NETS):
        c = (4 + i) / (2 if n in halve else 1)
        out += (f"*D_NET {n} {c}\n*CONN\n*CAP\n1 {n}:1 {c}\n"
                f"*RES\n1 {n}:1 {n}:2 20\n*END\n")
    return out


def _xc_sta_out(paths):
    listing = "".join(f"{pexlib.CRIT_MARK} {p}\n" for p in paths)
    return ("worst slack max 1\nworst slack min 1\n"
            + CLEAN_COUNTS.replace(
                f"{pexlib.CRIT_BEGIN}\n",
                f"{pexlib.CRIT_BEGIN}\n{listing}"))


def _xc_gate(tmp_path, monkeypatch, capsys, extract, halve=(),
             paths=("max 0.8 n0 n1 n2", "min 0.1 n3 n4 \\n5"),
             config_extra=None):
    """The gate on a workspace whose nom corner lists `paths` as its
    critical paths, with a real SPEF/DEF/LEF and magic faked by
    `extract` (pexlib.extract's signature)."""
    ws = make_ws_with_harden(tmp_path)
    final = ws / "harden" / "runs" / "run" / "final"
    (final / "spef" / "nom" / "tt_um_counter8.nom.spef").write_text(
        _xc_spef(halve), encoding="utf-8")
    (final / "def").mkdir()
    (final / "def" / "tt_um_counter8.def").write_text(
        "NETS 1 ;\n- n0 ( u0 Z ) + ROUTED Metal2 ( 0 0 ) ( 10 0 ) Via1_HV ;\n"
        "END NETS\n", encoding="utf-8")
    lefs = tmp_path / "lefs"
    lefs.mkdir()
    (lefs / "tech.lef").write_text(XC_TECH_LEF, encoding="utf-8")
    (lefs / "cells.lef").write_text("x", encoding="utf-8")
    resolved = final.parent / "resolved.json"
    config = json.loads(resolved.read_text(encoding="utf-8"))
    config.update({"TECH_LEFS": {"nom_*": str(lefs / "tech.lef")},
                   "CELL_LEFS": [str(lefs / "cells.lef")],
                   "EXTRA_LEFS": None})
    config.update(config_extra or {})
    resolved.write_text(json.dumps(config), encoding="utf-8")
    _patch_common(monkeypatch, tmp_path, xcheck=True)
    sta_out = _xc_sta_out(paths)

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=sta_out, stderr="")
    calls = []

    def fake_extract(*args, **kwargs):
        # the gate extracts with the PDK's magic tech, calibrated (#395)
        assert str(kwargs.get("magic_tech", "")).endswith(
            "/libs.tech/magic/gf180mcuD.tech"), kwargs
        calls.append(args)
        # the fixture DEF places no cell: none to extract alone (#581)
        assert kwargs.get("cells") == [], kwargs
        return (*extract(*args), {})
    monkeypatch.setattr(check_timing.checklib, "run_tool", fake_run)
    monkeypatch.setattr(check_timing.pexlib, "extract", fake_extract)
    code = check_timing.main(["--workspace", str(ws)])
    return code, json.loads(capsys.readouterr().out), calls


def _magic_agrees(*args):
    """magic's figures matching _xc_spef(): C to the femtofarad, R 20 ohm
    of wire (n0's 4.5 ohm via comes from the DEF)."""
    caps = {n: 4.0 + i for i, n in enumerate(XC_NETS)}
    return caps, {n: 20.0 for n in XC_NETS}


def test_the_critical_nets_cross_check_clean_with_per_net_ratios(
        tmp_path, monkeypatch, capsys):
    code, out, calls = _xc_gate(tmp_path, monkeypatch, capsys, _magic_agrees)
    assert code == 0, out
    [call] = calls
    assert call[2].name == "tech.lef" and [p.name for p in call[3]] == [
        "cells.lef"], call
    x = out["pex_xcheck"]
    assert x["severity"] == "error" and x["corner"] == "nom_tt_025C_3v30"
    assert x["extractor"] == "magic" and x["unmatched"] == []
    rows = {r["net"]: r for r in x["nets"]}
    # setup and hold taken in turn, each worst first; \n5 is unescaped
    assert [r["net"] for r in x["nets"]] == ["n0", "n3", "n1", "n4", "n2",
                                             "n5"]
    assert rows["n0"]["side"] == "setup" and rows["n3"]["side"] == "hold"
    assert rows["n2"]["c_ratio"] == 1.0 and rows["n2"]["slack_ns"] == 0.8
    # n0's 4.5 ohm via, from the tech LEF, on top of 20 ohm of wire
    assert rows["n0"]["magic_r_ohm"] == 24.5 and rows["n0"]["r_ratio"] == 1.225
    assert x["thresholds"]["c_tol"] == pexlib.C_TOL


def test_a_net_with_its_spef_caps_halved_is_a_pex_mismatch_error(
        tmp_path, monkeypatch, capsys):
    code, out, _ = _xc_gate(tmp_path, monkeypatch, capsys, _magic_agrees,
                            halve=("n4",))
    # a finding (exit 1) at gates.yaml's pex_xcheck severity, an error
    # since #395: gate.py's fail_severities [error] counts it
    assert code == 1, out
    [v] = out["violations"]
    assert v["kind"] == "pex_mismatch" and v["severity"] == "error", v
    assert v["refs"] == ["n4"] and "n4 (C x2.0" in v["msg"], v
    assert v["corner"] == "nom_tt_025C_3v30" and v["source"] == "magic", v


def test_a_critical_net_magic_does_not_have_is_named(
        tmp_path, monkeypatch, capsys):
    def magic_lacks_n1(*args):
        caps, res = _magic_agrees()
        del caps["n1"]
        return caps, res
    code, out, _ = _xc_gate(tmp_path, monkeypatch, capsys, magic_lacks_n1)
    [v] = out["violations"]
    assert v["kind"] == "pex_mismatch" and v["refs"] == ["n1"], v
    assert "only one extractor has: n1" in v["msg"], v
    assert out["pex_xcheck"]["unmatched"] == ["n1"]


def test_a_magic_run_that_writes_nothing_refuses(tmp_path, monkeypatch,
                                                  capsys):
    def magic_fails(*args):
        raise pexlib.PexError("eda magic (exit 1) wrote no flat.spice")
    code, out, _ = _xc_gate(tmp_path, monkeypatch, capsys, magic_fails)
    assert code == 2, out
    assert "second-extractor cross-check" in out["error"], out
    assert "flat.spice" in out["error"], out


def test_magic_matching_no_critical_net_refuses(tmp_path, monkeypatch,
                                                capsys):
    code, out, _ = _xc_gate(tmp_path, monkeypatch, capsys,
                            lambda *a: ({"other": 1.0}, {}))
    assert code == 2 and "none of the 6 critical net(s)" in out["error"], out


def test_a_bad_spef_refuses_not_crashes(tmp_path, monkeypatch, capsys):
    def magic_then_break_spef(*args):
        spef = (tmp_path / "ws" / "harden" / "runs" / "run" / "final"
                / "spef" / "nom" / "tt_um_counter8.nom.spef")
        spef.write_text("*SPEF\n*C_UNIT 1 XF\n", encoding="utf-8")
        return _magic_agrees()
    code, out, _ = _xc_gate(tmp_path, monkeypatch, capsys,
                            magic_then_break_spef)
    assert code == 2 and "C_UNIT" in out["error"], out


def test_no_tech_lef_for_the_corner_refuses(tmp_path, monkeypatch, capsys):
    code, out, calls = _xc_gate(tmp_path, monkeypatch, capsys, _magic_agrees,
                                config_extra={"TECH_LEFS": {"max_*": "x"}})
    assert code == 2 and "TECH_LEFS" in out["error"], out
    assert calls == []


def test_no_usable_critical_net_refuses_not_passes(tmp_path, monkeypatch,
                                                   capsys):
    """A cross-check with nothing to check did not run: a refusal, whether
    OpenSTA listed no path or only paths with no finite slack."""
    for i, paths in enumerate(((), ("max INF n0", "min NaN n3"))):
        code, out, calls = _xc_gate(tmp_path / str(i), monkeypatch, capsys,
                                    _magic_agrees, paths=paths)
        assert code == 2 and calls == [], out
        assert "none names a net with a finite slack" in out["error"], out


def test_an_unclocked_corner_skips_the_cross_check_by_name(tmp_path):
    """No clock reaches the corner: clock_unconstrained fails it by name,
    and the cross-check says why it has no nets instead of refusing."""
    r = {"corner": "nom_tt_025C_3v30", "critical_paths": [],
         "setup_ws": math.inf, "hold_ws": math.inf}
    x = check_timing.pex_xcheck(r, tmp_path, "t", {}, tmp_path, tmp_path)
    assert x["nets"] == [] and "no clock" in x["skipped"], x


def test_a_corner_with_one_side_clocked_and_no_usable_net_refuses(tmp_path):
    """Only a corner no clock reaches on either side may skip: one finite
    worst slack and no usable net is a refusal."""
    for setup_ws, hold_ws in ((1.0, math.inf), (math.inf, 0.5)):
        r = {"corner": "nom_tt_025C_3v30", "critical_paths": [],
             "setup_ws": setup_ws, "hold_ws": hold_ws}
        with pytest.raises(check_timing.CheckError,
                           match="none names a net with a finite slack"):
            check_timing.pex_xcheck(r, tmp_path, "t", {}, tmp_path, tmp_path)


def test_magic_names_with_def_escapes_match_the_spef(tmp_path, monkeypatch,
                                                     capsys):
    """magic keeps a DEF name's backslashes (`n\\5`); OpenSTA and the
    SPEF drop them - the two still meet."""
    def magic_escaped(*args):
        caps, res = _magic_agrees()
        caps["n\\5"], res["n\\5"] = caps.pop("n5"), res.pop("n5")
        return caps, res
    code, out, _ = _xc_gate(tmp_path, monkeypatch, capsys, magic_escaped)
    assert code == 0 and out["pex_xcheck"]["unmatched"] == [], out


def test_a_spef_number_pexlib_cannot_read_refuses_with_the_corner(
        tmp_path, monkeypatch, capsys):
    def magic_then_triplet(*args):
        spef = (tmp_path / "ws" / "harden" / "runs" / "run" / "final"
                / "spef" / "nom" / "tt_um_counter8.nom.spef")
        spef.write_text("*SPEF\n*D_NET n0 0.1:0.2:0.3\n*END\n",
                        encoding="utf-8")
        return _magic_agrees()
    code, out, _ = _xc_gate(tmp_path, monkeypatch, capsys,
                            magic_then_triplet)
    assert code == 2, out
    assert "second-extractor cross-check (corner nom_tt_025C_3v30)" in out[
        "error"], out
    assert "0.1:0.2:0.3" in out["error"], out


def test_xcheck_inputs_rebase_a_moved_pdk_root(tmp_path):
    new = tmp_path / "pdks"
    (new / "p" / "techlef").mkdir(parents=True)
    tech = new / "p" / "techlef" / "nom.tlef"
    tech.write_text("x", encoding="utf-8")
    here = tmp_path / "cells.lef"
    here.write_text("x", encoding="utf-8")
    config = {"PDK_ROOT": "/old/pdks/",
              "TECH_LEFS": {"nom_*": "/old/pdks/p/techlef/nom.tlef",
                            "max_*": "/old/pdks/p/techlef/max.tlef"},
              "CELL_LEFS": "/old/pdks/p/cells.lef", "EXTRA_LEFS": [str(here)]}
    t, lefs = check_timing.xcheck_inputs(config, "nom_tt_025C_3v30", new)
    assert t == tech
    assert lefs == [new / "p" / "cells.lef", here]
    with pytest.raises(check_timing.CheckError, match="CELL_LEFS"):
        check_timing.xcheck_inputs({"TECH_LEFS": "t"}, "nom_x", new)


def test_xcheck_runs_on_the_nominal_corner():
    assert check_timing.xcheck_corner(
        ["max_ss_125C_3v00", "nom_tt_025C_3v30"]) == "nom_tt_025C_3v30"
    assert check_timing.xcheck_corner(
        ["max_ss", "nom_ff_n40C"]) == "nom_ff_n40C"
    assert check_timing.xcheck_corner(["min_x"]) == "min_x"


def test_the_shipped_gates_yaml_makes_the_cross_check_an_error():
    assert check_timing.pex_xcheck_severity() == "error"


def test_a_timing_row_naming_no_cross_check_severity_warns(tmp_path):
    (tmp_path / "gates.yaml").write_text(
        "gates:\n  vde:\n    timing:\n      tool: timing\n",
        encoding="utf-8")
    assert check_timing.pex_xcheck_severity(
        tmp_path / "gates.yaml") == "warning"


def test_only_the_xcheck_corner_lists_its_critical_paths(
        tmp_path, monkeypatch, capsys):
    ws = make_ws_with_harden(tmp_path, corners=("max_ss_125C_3v00",
                                                "nom_tt_025C_3v30"))
    _patch_common(monkeypatch, tmp_path)
    _passing_sta(monkeypatch)
    code = check_timing.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    scripts = _sta_scripts(ws)
    listed = {k for k, tcl in scripts.items() if pexlib.CRIT_BEGIN in tcl}
    assert len(listed) == 1 and "nom" in next(iter(listed)), scripts.keys()
    tcl = next(t for k, t in scripts.items() if k in listed)
    # before the crosstalk bound's SPEF re-read, which would change slacks
    assert tcl.index(pexlib.CRIT_BEGIN) < tcl.index(check_timing.SI_BEGIN)


def test_a_mismatch_with_no_ratio_names_both_figures():
    """An OpenRCX figure of 0 has no ratio; the warning shows both figures
    rather than `C xNone`."""
    x = {"corner": "nom_tt_025C_3v30", "unmatched": [], "nets": [
        {"net": "n7", "c_ratio": None, "r_ratio": 1.0, "rcx_c_ff": 0.0,
         "magic_c_ff": 4.0, "pins": 2, "c_ratio_less_pins": None,
         "magic_c_less_pins_ff": 3.2, "rcx_r_ohm": 10.0, "magic_r_ohm": 10.0,
         "r_ratio_less_pins": 1.0, "magic_r_less_pins_ohm": 10.0,
         "c_mismatch": True, "r_mismatch": False}]}
    (v,) = check_timing.pex_violations(x, "t", "warning")
    assert "n7 (C 3.2 against 0.0 ff, R x1.0)" in v["msg"], v
    assert "None" not in v["msg"], v


# --- per-clock slack floors (#497) ---------------------------------------

def _two_clock_sta(slow=(0.5, 0.3), fast=(0.05, 0.2)):
    """Two clocks: slow at +0.5 ns setup, fast at +0.05 ns - both positive,
    so the overall slack passes as before."""
    section = ("chipflow_clock_slack_begin\n"
               f"chipflow_clock_slack max {slow[0]} {{slow}}\n"
               f"chipflow_clock_slack min {slow[1]} {{slow}}\n"
               f"chipflow_clock_slack max {fast[0]} {{fast}}\n"
               f"chipflow_clock_slack min {fast[1]} {{fast}}\n"
               "chipflow_clock_slack_end\n")
    clean = CLEAN_COUNTS.replace(
        "chipflow_clock_slack max 7.97 {clk}\n"
        "chipflow_clock_slack min 2.23 {clk}\n", "")
    setup, hold = (min(float(a), float(b)) for a, b in zip(slow, fast))
    return (f"worst slack max {setup}\nworst slack min {hold}\n"
            + clean.replace("chipflow_clock_slack_begin\n"
                            "chipflow_clock_slack_end\n", section))


def _floors(text, domains="[slow, fast]"):
    return (f"clock: {{period_ns: 20, domains: {domains}, primary: slow}}\n"
            f"timing:\n  min_slack_ns: {text}\n")


def test_parse_clock_slack_reads_each_clock():
    clocks = check_timing.parse_clock_slack(_two_clock_sta())
    assert clocks == {"slow": {"setup_ws": 0.5, "hold_ws": 0.3},
                      "fast": {"setup_ws": 0.05, "hold_ws": 0.2}}


@pytest.mark.parametrize("text", [
    "worst slack max 1\n",                                    # no section
    "chipflow_clock_slack_begin\nchipflow_clock_slack max 1 {clk}\n",
    "chipflow_clock_slack_begin\nchipflow_clock_slack max 1 {clk}\n"
    "chipflow_clock_slack_end\n",                             # one side
])
def test_parse_clock_slack_without_a_whole_section_refuses(text):
    with pytest.raises(check_timing.CheckError):
        check_timing.parse_clock_slack(text)


def test_a_clock_under_its_floor_fails_naming_clock_and_corner(
        tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys, _two_clock_sta(),
                      _floors("{fast: {setup: 0.1}}"))
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == ["clock_slack_below"]
    v = out["violations"][0]
    assert v["refs"] == ["fast"] and v["corner"] == "nom_tt_025C_3v30"
    assert "fast" in v["msg"] and "0.0500" in v["msg"] and "0.1" in v["msg"]
    corner = out["corners"]["nom_tt_025C_3v30"]
    assert corner["clocks"]["fast"] == {"setup_ws": 0.05, "hold_ws": 0.2}
    assert out["min_slack_ns"] == {"fast": {"setup": 0.1}}


def test_a_floor_on_the_other_clock_only_passes(tmp_path, monkeypatch,
                                                capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys, _two_clock_sta(),
                      _floors("{slow: {setup: 0.1, hold: 0.1}}"))
    assert code == 0, out
    assert out["corners"]["nom_tt_025C_3v30"]["clocks"]["slow"] == {
        "setup_ws": 0.5, "hold_ws": 0.3}


def test_a_hold_floor_is_held_to_the_hold_slack(tmp_path, monkeypatch,
                                                capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys, _two_clock_sta(),
                      _floors("{slow: {hold: 0.4}}"))
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == ["clock_slack_below"]
    assert "hold" in out["violations"][0]["msg"]


def test_negative_slack_still_fails_as_setup_violation_with_floors(
        tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      _two_clock_sta(fast=(-0.06, 0.2)),
                      _floors("{slow: {setup: 0.1}}"))
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == ["setup_violation"]


def test_a_floor_on_a_clock_the_sdc_never_makes_fails(tmp_path, monkeypatch,
                                                     capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys, _two_clock_sta(),
                      _floors("{clk_pre: {setup: 0.1}}",
                              domains="[slow, fast, clk_pre]"))
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == [
        "clock_slack_unknown_clock"]


def test_a_floor_on_a_clock_with_no_path_fails(tmp_path, monkeypatch,
                                              capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      _two_clock_sta(fast=("INF", "INF")),
                      _floors("{fast: {setup: 0.1}}"))
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == ["clock_slack_no_path"]
    assert out["corners"]["nom_tt_025C_3v30"]["clocks"]["fast"] == {
        "setup_ws": None, "hold_ws": None}


def test_a_bad_floor_refuses(tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys, _two_clock_sta(),
                      _floors("{fast: {setup: -0.1}}"))
    assert code == 2, out


@pytest.mark.parametrize("text,kind", [
    ("{fast: {setup: 0.1}}", None),
    ("{vco: {setup: 0.1}}", "min_slack_unknown_clock"),
    ("{fast: {setup: -1}}", "bad_min_slack"),
    ("{fast: {}}", "bad_min_slack"),
    ("{fast: {rise: 0.1}}", "bad_min_slack"),
    ("{fast: {setup: true}}", "bad_min_slack"),
    ("[fast]", "bad_min_slack"),
])
def test_spec_lint_checks_min_slack(text, kind):
    import speclib
    import yaml
    spec = yaml.safe_load("top: t\nrequirements: [{id: R1, text: x, "
                          "check: sim}]\n" + _floors(text))
    kinds = [v["kind"] for v in speclib.lint_spec(spec)]
    assert kinds == ([kind] if kind else []), kinds


def test_spec_lint_takes_a_floor_on_a_jitter_budgeted_generated_clock():
    import speclib
    import yaml
    spec = yaml.safe_load(
        "top: t\nrequirements: [{id: R1, text: x, check: sim}]\n"
        "clock: {period_ns: 20, domains: [clk], "
        "jitter: {clk_pre: {ps_rms: 12}}}\n"
        "timing: {min_slack_ns: {clk_pre: {setup: 0.2}}}\n")
    assert speclib.lint_spec(spec) == []


@pytest.mark.slow
def test_real_opensta_reports_each_clocks_own_slack(tmp_path):
    """tiny2's clk and its /2 generated clock div, timed by real OpenSTA:
    each gets its own finite worst slack and the worst of them is the
    overall worst slack."""
    r = _tiny2_corner(tmp_path, tiny2_sdc())
    assert set(r["clocks"]) == {"clk", "div"}, r["clocks"]
    for side in ("setup_ws", "hold_ws"):
        vals = [c[side] for c in r["clocks"].values()]
        assert all(math.isfinite(v) for v in vals), r["clocks"]
        assert min(vals) == pytest.approx(r[side], abs=0.006), (side, r)


# --- #555: an unconstrained_ok waiver may not hide an untimed reset release

SYNC_NETLIST = """module tt_um_sync(input clk, input rst_n, input a, output y, output w);
 wire s0q, rst_sync;
 gf180mcu_fd_sc_mcu7t5v0__dffrnq_1 s0(.D(1'b1), .RN(rst_n), .CLK(clk), .Q(s0q));
 gf180mcu_fd_sc_mcu7t5v0__dffrnq_1 s1(.D(s0q), .RN(rst_n), .CLK(clk), .Q(rst_sync));
 gf180mcu_fd_sc_mcu7t5v0__dffrnq_1 f_ok(.D(a), .RN(rst_sync), .CLK(clk), .Q(w));
 gf180mcu_fd_sc_mcu7t5v0__dffrnq_1 f_bad(.D(a), .RN(rst_n), .CLK(clk), .Q(y));
endmodule
"""
SYNC_SDC = """create_clock -name clk -period 20 [get_ports clk]
set_input_delay 1 -clock clk [get_ports a]
set_output_delay 0 -clock clk [get_ports {y w}]
"""


def _sync_corner(tmp_path, netlist, sdc=SYNC_SDC):
    top, corner = "tt_um_sync", "nom_tt_025C_3v30"
    final = tmp_path / "final"
    for sub in ("nl", "sdc", "spef/nom"):
        (final / sub).mkdir(parents=True, exist_ok=True)
    (final / "nl" / f"{top}.nl.v").write_text(netlist, encoding="utf-8")
    (final / "sdc" / "t.sdc").write_text(sdc, encoding="utf-8")
    (final / "spef" / "nom" / f"{top}.nom.spef").write_text(
        TINY_SPEF.split("*D_NET")[0].replace("tt_um_tiny", top)
        + "*D_NET y 0.001\n*CONN\n*I f_bad:Q O\n*P y O\n*END\n",
        encoding="utf-8")
    pdk = check_timing._pdk_root()
    r = check_timing.run_corner(final, top, corner, pdk, tmp_path,
                                final / "sdc" / "t.sdc", "")
    pins = check_timing.async_release_pins(
        final, top, check_timing.ttlib.stdcell_liberty_path(corner, pdk),
        tmp_path / "work")
    return r, pins


@pytest.mark.slow
def test_real_untimed_reset_release_fails_past_a_waiver(tmp_path):
    """#555. rst_n has no input delay, so only an unconstrained path reaches
    the pins it drives - and OpenSTA's check_setup lists none of them as an
    unconstrained endpoint, so nothing used to fail. The synchroniser
    stages' RN is released asynchronously by design and f_ok's RN comes
    from the synchroniser (a timed recovery path); f_bad's is raw and
    untimed, and a waiver of "*" does not cover it."""
    r, pins = _sync_corner(tmp_path, SYNC_NETLIST)
    assert "unconstrained_endpoint" not in r["check_setup"], r
    assert pins == {"f_ok/RN", "f_bad/RN"}, pins
    assert r["async_timed"] == {"f_ok/RN"}, r["async_timed"]
    assert check_timing.signoff_violations(r, "tt_um_sync", ["*"]) == []
    vs = check_timing.async_release_violations(r, "tt_um_sync", pins, ["*"])
    assert [(v["kind"], v["refs"]) for v in vs] == [
        ("async_release_untimed", ["f_bad/RN"])], vs
    assert "f_bad/RN (unconstrained_ok '*' does not cover it)" \
        in vs[0]["msg"], vs[0]["msg"]
    assert "s0/RN" not in vs[0]["msg"] and "s1/RN" not in vs[0]["msg"]


@pytest.mark.slow
@pytest.mark.parametrize("netlist,sdc", [
    # f_bad on the synchroniser too
    (SYNC_NETLIST.replace(".D(a), .RN(rst_n)", ".D(a), .RN(rst_sync)"),
     SYNC_SDC),
    # or the raw reset timed as a synchronous input
    (SYNC_NETLIST, SYNC_SDC + "set_input_delay 1 -clock clk "
     "[get_ports rst_n]\n"),
])
def test_real_timed_reset_release_passes(tmp_path, netlist, sdc):
    r, pins = _sync_corner(tmp_path, netlist, sdc)
    assert check_timing.async_release_violations(r, "tt_um_sync", pins,
                                                 []) == []


@pytest.mark.slow
def test_real_false_path_on_the_reset_leaves_it_untimed(tmp_path):
    r, pins = _sync_corner(
        tmp_path, SYNC_NETLIST,
        SYNC_SDC + "set_input_delay 1 -clock clk [get_ports rst_n]\n"
        "set_false_path -from [get_ports rst_n]\n")
    vs = check_timing.async_release_violations(r, "tt_um_sync", pins, [])
    assert [(v["kind"], v["refs"]) for v in vs] == [
        ("async_release_untimed", ["f_bad/RN"])], vs


@pytest.mark.slow
def test_real_tied_reset_pins_are_not_judged(tmp_path):
    netlist = SYNC_NETLIST.replace(
        " wire s0q, rst_sync;\n",
        " wire s0q, rst_sync, one;\n"
        " gf180mcu_fd_sc_mcu7t5v0__tieh t0(.Z(one));\n").replace(
        ".D(a), .RN(rst_n)", ".D(a), .RN(one)").replace(
        ".D(a), .RN(rst_sync)", ".D(a), .RN(1'b1)")
    r, pins = _sync_corner(tmp_path, netlist)
    assert pins == set(), pins


def test_async_release_violations_names_untimed_pins_only():
    r = {"corner": "c", "async_timed": {"f_ok/RN"}}
    vs = check_timing.async_release_violations(
        r, "t", {"f_ok/RN", "f_bad/RN", "g/SETN"}, ["g/*"])
    assert [(v["kind"], v["refs"]) for v in vs] == [
        ("async_release_untimed", ["f_bad/RN", "g/SETN"])], vs
    assert "g/SETN (unconstrained_ok 'g/*' does not cover it)" \
        in vs[0]["msg"]
    assert check_timing.async_release_violations(r, "t", set(), []) == []


def test_a_missing_async_section_refuses_only_with_pins_to_judge():
    r = {"corner": "c", "async_timed": None}
    assert check_timing.async_release_violations(r, "t", set(), []) == []
    with pytest.raises(check_timing.CheckError, match="async_timed_begin"):
        check_timing.async_release_violations(r, "t", {"f/RN"}, [])


def test_parse_async_timed_reads_escaped_names():
    out = ("x\nchipflow_async_timed_begin\n"
           "chipflow_async_timed u\\.f\\[3\\]/RN\n"
           "chipflow_async_timed g/SETN\n"
           "chipflow_async_timed_end\n")
    assert check_timing.parse_async_timed(out) == {"u.f[3]/RN", "g/SETN"}
    assert check_timing.parse_async_timed(
        "chipflow_async_timed_begin\nchipflow_async_timed g/RN\n") is None


def test_the_gate_fails_on_an_untimed_reset_release(tmp_path, monkeypatch,
                                                     capsys):
    monkeypatch.setattr(check_timing, "async_release_pins",
                        lambda *a: {"f_bad/RN"})
    sta = (_good_slack(_fixture("check_setup_unclocked.txt")
                       .replace("Warning: There is 1 unclocked "
                                "register/latch pin.\n  f2/CLK\n", ""))
           + "chipflow_async_timed_begin\nchipflow_async_timed_end\n")
    code, out = _gate(tmp_path, monkeypatch, capsys, sta,
                      "timing: {unconstrained_ok: ['*']}\n")
    assert code == 1, out
    assert {v["kind"] for v in out["violations"]} == {"async_release_untimed"}
