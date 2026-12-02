"""engine/scripts/check_synth.py: the synth gate (docs/design.md 1.5's
`synth` row, "### M3."). Runs REAL yosys (synth + dfflibmap/abc against the
gf180mcu liberty) through the eda image - not hermetic, needs the eda image,
same recipe tests/check.sh's own yosys-synth-gf180mcu smoke uses."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
SCRIPTS = ENGINE / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))

import check_synth  # noqa: E402
import gate  # noqa: E402
import yaml as _yaml  # noqa: E402

GATES_YAML = ENGINE / "reference" / "gates.yaml"


def _synth_gate_row():
    rows = _yaml.safe_load(GATES_YAML.read_text(encoding="utf-8"))["gates"]["vde"]
    return rows["synth"]


CLEAN_V = """\
module top (input wire clk, input wire rst, output reg [3:0] count);
  always @(posedge clk) count <= rst ? 4'd0 : count + 4'd1;
endmodule
"""

# gates.yaml's own named fault for `synth`: "a combinational loop". `lp`
# feeds `count`'s own next-state calculation (an output) so it survives
# yosys's dead-code elimination - proved empirically while building this
# gate (an unread loop wire is optimized away before the loop check ever
# sees it).
LOOP_V = """\
module top (input wire clk, input wire rst, output reg [3:0] count);
  wire lp;
  assign lp = lp ^ count[0];
  always @(posedge clk)
    count <= rst ? 4'd0 : (count + 4'd1) ^ {3'd0, lp};
endmodule
"""


def make_ws(tmp_path: Path, rtl_text: str, top: str = "top") -> Path:
    ws = tmp_path / "ws"
    (ws / "rtl").mkdir(parents=True)
    (ws / "spec").mkdir(parents=True)
    (ws / "rtl" / "top.v").write_text(rtl_text, encoding="utf-8")
    (ws / "spec" / "spec.yaml").write_text(
        f"top: {top}\nrequirements: []\n", encoding="utf-8")
    return ws


@pytest.mark.slow
def test_clean_design_synths(tmp_path, capsys):
    ws = make_ws(tmp_path, CLEAN_V)
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["status"] == "pass"
    assert out["violations"] == []
    assert out["area"] and out["area"] > 0
    assert any(c.startswith("gf180mcu_fd_sc_mcu9t5v0__") for c in out["cells"])
    assert (ws / "synth" / "top.v").is_file()


@pytest.mark.slow
def test_combinational_loop_fails(tmp_path, capsys):
    ws = make_ws(tmp_path, LOOP_V)
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    kinds = {v["kind"] for v in out["violations"]}
    assert "combinational_loop" in kinds
    gate_result = gate.evaluate("synth", _synth_gate_row(), out)
    assert gate_result["status"] == "fail"


# a net read but never driven (`dangling` here) - proved empirically to
# print through yosys's ORDINARY synth/opt flow, same as LOOP_V's own loop
# (no `check -assert` needed, and none run: see check_synth.py's own header
# on why that specific pass was rejected).
NO_DRIVER_V = """\
module top (input wire clk, input wire rst, output reg [3:0] count,
            output wire dangling);
  wire [3:0] unused_net;
  assign dangling = unused_net[0];
  always @(posedge clk) count <= rst ? 4'd0 : count + 4'd1;
endmodule
"""


@pytest.mark.slow
def test_undriven_net_fails(tmp_path, capsys):
    ws = make_ws(tmp_path, NO_DRIVER_V)
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    kinds = {v["kind"] for v in out["violations"]}
    assert "no_driver" in kinds
    gate_result = gate.evaluate("synth", _synth_gate_row(), out)
    assert gate_result["status"] == "fail"


def test_empty_netlist_is_refused(tmp_path, capsys, monkeypatch):
    # cell_histogram returns {} whenever the LAST "<N> <area> cells" summary
    # line reports zero rows under it - defense in depth, since a
    # genuinely-zero-cell design never reaches this far in practice
    # (run_yosys's own "no area line" guard refuses it first, proved
    # empirically: yosys's `stat -liberty` prints neither a cells summary
    # nor a Chip area line at all for a true zero-cell design). Faked
    # directly so the explicit empty-netlist refusal is tested on its own.
    ws = make_ws(tmp_path, CLEAN_V)
    fake_output = ("        1 wires\n"
                  "        0 0.0 cells\n\n"
                  "   Chip area for module '\\top': 0.0\n")
    monkeypatch.setattr(check_synth, "run_yosys",
                        lambda *a, **k: (fake_output, []))
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "no cells" in out["remediation"]


def test_missing_spec_yaml_is_an_error(tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "rtl").mkdir(parents=True)
    (ws / "rtl" / "top.v").write_text(CLEAN_V, encoding="utf-8")
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2
    assert out["status"] == "error"


def test_no_rtl_files_is_an_error(tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "rtl").mkdir(parents=True)
    (ws / "spec").mkdir(parents=True)
    (ws / "spec" / "spec.yaml").write_text(
        "top: top\nrequirements: []\n", encoding="utf-8")
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2
    assert "no .v/.sv files" in out["remediation"]


def test_launcher_failure_is_an_error(tmp_path, capsys, monkeypatch):
    ws = make_ws(tmp_path, CLEAN_V)
    bad_eda = tmp_path / "bad-eda.sh"
    bad_eda.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
    bad_eda.chmod(0o755)
    monkeypatch.setattr(check_synth, "EDA_BIN", bad_eda)
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert out["status"] == "error"


def test_cell_histogram_flags_unmapped_cells():
    output = """\
        2 wires
       28 1.09E+03 cells
        3   84.672   gf180mcu_fd_sc_mcu9t5v0__and3_1
        1       -    $_DFF_P_

   Chip area for module '\\top': 100.0
"""
    cells = check_synth.cell_histogram(output)
    assert cells["$_DFF_P_"] == 1
    assert cells["gf180mcu_fd_sc_mcu9t5v0__and3_1"] == 3


def test_cell_histogram_flags_latches_not_delay_cells():
    output = """\
        3 1.00E+02 cells
        1   50.0   gf180mcu_fd_sc_mcu9t5v0__latq_1
        2   25.0   gf180mcu_fd_sc_mcu9t5v0__dlya_1

   Chip area for module '\\top': 100.0
"""
    cells = check_synth.cell_histogram(output)
    latches = [c for c in cells if check_synth.LATCH_RE.search(c)]
    assert latches == ["gf180mcu_fd_sc_mcu9t5v0__latq_1"]
    assert not any(check_synth.LATCH_RE.search(c) for c in cells if "dly" in c)


def test_cell_histogram_uses_the_last_cells_section():
    # `synth`'s own internal passes print more than one such section (a
    # generic pre-abc breakdown, then the post-abc/liberty one this gate
    # wants) - only the LAST is counted.
    output = """\
        1 0 cells
        1     -    $_NOT_

        1 1.00E+01 cells
        1   10.0   gf180mcu_fd_sc_mcu9t5v0__clkinv_1

   Chip area for module '\\top': 10.0
"""
    cells = check_synth.cell_histogram(output)
    assert cells == {"gf180mcu_fd_sc_mcu9t5v0__clkinv_1": 1}


# ---- the standard-cell library is the spec's to choose (a /msde PLL on
# the TT GF template uses mcu7t5v0 at 3.3 V; synth used to hardcode
# mcu9t5v0 5 V and ignore any spec key).

DLY_V = """\
module top (input wire clk, input wire rst, output reg [3:0] count,
            output wire d);
  always @(posedge clk) count <= rst ? 4'd0 : count + 4'd1;
  gf180mcu_fd_sc_mcu7t5v0__dlya_1 u0 (.I(count[0]), .Z(d));
endmodule
"""

# the PLL track's workaround: a blackbox stub so yosys elaborates a cell it
# was never told about - it must not hide a cell the chosen lib lacks.
STUB_V = DLY_V + """\
(* blackbox *)
module gf180mcu_fd_sc_mcu7t5v0__dlya_1 (input wire I, output wire Z);
endmodule
"""


def _spec(ws: Path, extra: str) -> None:
    (ws / "spec" / "spec.yaml").write_text(
        f"top: top\nrequirements: []\n{extra}", encoding="utf-8")


def test_choose_std_cell_defaults_and_spec_key():
    assert check_synth.choose_std_cell({"top": "t"}) == {
        "library": "gf180mcu_fd_sc_mcu9t5v0", "corner": "tt_025C_5v00",
        "source": "default"}
    # a TT target gets the TT GF template's own synthesis liberty
    assert check_synth.choose_std_cell({"tt_pins": {"clk": "clk"}}) == {
        "library": "gf180mcu_fd_sc_mcu7t5v0", "corner": "tt_025C_3v30",
        "source": "tt_template"}
    got = check_synth.choose_std_cell(
        {"std_cell": {"library": "gf180mcu_fd_sc_mcu7t5v0",
                      "corner": "ss_125C_3v00"}})
    assert (got["library"], got["corner"]) == (
        "gf180mcu_fd_sc_mcu7t5v0", "ss_125C_3v00")
    # the spec's key outranks the TT default
    got = check_synth.choose_std_cell(
        {"tt_pins": {"clk": "clk"},
         "std_cell": {"library": "gf180mcu_fd_sc_mcu9t5v0"}})
    assert got["library"] == "gf180mcu_fd_sc_mcu9t5v0"


@pytest.mark.parametrize("bad", [
    {"library": "sky130_fd_sc_hd"},
    {"library": "gf180mcu_fd_sc_mcu7t5v0", "corner": "../../etc"},
    {"library": "gf180mcu_fd_sc_mcu7t5v0", "voltage": 3.3},
    "gf180mcu_fd_sc_mcu7t5v0",
])
def test_choose_std_cell_refuses_a_bad_key(bad):
    with pytest.raises(check_synth.CheckError):
        check_synth.choose_std_cell({"std_cell": bad})


@pytest.mark.slow
def test_spec_asking_for_mcu7t5v0_gets_that_lib(tmp_path, capsys):
    ws = make_ws(tmp_path, DLY_V)
    _spec(ws, "std_cell: {library: gf180mcu_fd_sc_mcu7t5v0, "
              "corner: tt_025C_3v30}\n")
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["std_cell"]["liberty"] == \
        "gf180mcu_fd_sc_mcu7t5v0__tt_025C_3v30.lib"
    assert all(c.startswith("gf180mcu_fd_sc_mcu7t5v0__") for c in out["cells"])
    # the instantiated delay cell is kept, no blackbox stub needed
    assert out["cells"]["gf180mcu_fd_sc_mcu7t5v0__dlya_1"] == 1


@pytest.mark.slow
def test_cell_missing_from_the_chosen_lib_fails_loudly(tmp_path, capsys):
    ws = make_ws(tmp_path, DLY_V)
    _spec(ws, "std_cell: {library: gf180mcu_fd_sc_mcu9t5v0}\n")
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    v = next(v for v in out["violations"] if v["kind"] == "cell_not_in_liberty")
    assert "gf180mcu_fd_sc_mcu7t5v0__dlya_1" in v["msg"]
    assert "mcu9t5v0" in v["msg"]


@pytest.mark.slow
def test_blackbox_stub_does_not_hide_a_missing_cell(tmp_path, capsys):
    ws = make_ws(tmp_path, STUB_V)
    _spec(ws, "std_cell: {library: gf180mcu_fd_sc_mcu9t5v0}\n")
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == ["cell_not_in_liberty"]
    # same stub, the lib that has the cell: a clean pass
    _spec(ws, TT_LIB)
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["std_cell"]["library"] == "gf180mcu_fd_sc_mcu7t5v0"


# ---- a hierarchical design (top + submodules): synth flattens, so the
# design's own modules are never counted as cells (they used to come back
# cell_not_in_liberty, one per submodule plus stat's "submodules" row),
# while a genuinely foreign cell inside a submodule still fails.

HIER_V = """\
module top (input wire clk, input wire rst, output wire [3:0] count,
            output wire d);
  wire [3:0] c;
  ctr u_ctr (.clk(clk), .rst(rst), .count(c));
  dly u_dly (.a(c[0]), .z(d));
  assign count = c;
endmodule
module ctr (input wire clk, input wire rst, output reg [3:0] count);
  always @(posedge clk) count <= rst ? 4'd0 : count + 4'd1;
endmodule
module dly (input wire a, output wire z);
  (* keep *) wire mid;
  (* keep *) gf180mcu_fd_sc_mcu7t5v0__dlya_1 u_d0 (.I(a), .Z(mid));
  (* keep *) gf180mcu_fd_sc_mcu7t5v0__dlya_1 u_d1 (.I(mid), .Z(z));
endmodule
"""

# the same hierarchy, but a submodule instantiates a cell no gf180mcu
# library has, behind a blackbox stub so yosys elaborates it.
HIER_FOREIGN_V = HIER_V.replace(
    "gf180mcu_fd_sc_mcu7t5v0__dlya_1 u_d1", "foreign_dly u_d1") + """\
(* blackbox *)
module foreign_dly (input wire I, output wire Z);
endmodule
"""

TT_LIB = "std_cell: {library: gf180mcu_fd_sc_mcu7t5v0, corner: tt_025C_3v30}\n"


@pytest.mark.slow
def test_hierarchical_design_passes_and_keeps_its_cells(tmp_path, capsys):
    ws = make_ws(tmp_path, HIER_V)
    _spec(ws, TT_LIB + "must_keep: [u_d0, u_d1]\n")
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["violations"] == []
    assert all(c.startswith("gf180mcu_fd_sc_mcu7t5v0__") for c in out["cells"])
    assert out["cells"]["gf180mcu_fd_sc_mcu7t5v0__dlya_1"] == 2
    # the counter's flops inside u_ctr are counted, not hidden behind it
    assert any("dff" in c for c in out["cells"])
    assert (ws / "synth" / "top.json").is_file()


@pytest.mark.slow
def test_hierarchical_design_with_a_foreign_cell_fails(tmp_path, capsys):
    ws = make_ws(tmp_path, HIER_FOREIGN_V)
    _spec(ws, TT_LIB)
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert [(v["kind"], "foreign_dly" in v["msg"])
            for v in out["violations"]] == [("cell_not_in_liberty", True)]


@pytest.mark.slow
def test_must_keep_name_lost_in_synth_fails(tmp_path, capsys):
    ws = make_ws(tmp_path, HIER_V)
    _spec(ws, TT_LIB + "must_keep: [u_d0, u_gone]\n")
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    v = [v for v in out["violations"] if v["kind"] == "must_keep_removed"]
    assert len(v) == 1 and "u_gone" in v[0]["msg"]
    assert "u_d0" not in v[0]["msg"]


@pytest.mark.parametrize("bad", ["u_d0", [""], [3]])
def test_must_keep_must_be_a_list_of_names(bad):
    with pytest.raises(check_synth.CheckError):
        check_synth.spec_must_keep({"must_keep": bad})
    assert check_synth.spec_must_keep({}) == []


# yosys's own undriven-wire lines: a scalar, and a bus bit, which yosys 0.70
# prints as the only line for it ("\bus [0]", a space before the index)
@pytest.mark.parametrize("line,name", [
    ("Warning: Wire top.\\dangling is used but has no driver.",
     "top.\\dangling"),
    ("Warning: Wire top.\\unused_net [0] is used but has no driver.",
     "top.\\unused_net [0]"),
], ids=["scalar", "bus-bit"])
def test_no_driver_re_reads_scalar_and_bus_bit(line, name):
    assert check_synth.NO_DRIVER_RE.findall("x\n" + line + "\ny\n") == [name]


# --- the LibreLane recipe (#63): a spec with tt_pins -----------------------

def test_recipe_is_librelane_only_for_a_spec_harden_builds():
    assert check_synth.recipe({"top": "t", "tt_pins": {"clk": "clk"}}) \
        == "librelane"
    assert check_synth.recipe({"top": "t"}) == "generic"
    assert check_synth.recipe({"top": "t", "tt_pins": {}}) == "generic"


def _metrics(**ws):
    out = {}
    for corner, (setup, hold) in ws.items():
        out[f"timing__setup__ws__corner:{corner}"] = setup
        out[f"timing__hold__ws__corner:{corner}"] = hold
    return out


def test_sta_corners_reads_each_corner_and_drops_unconstrained_slack():
    got = check_synth.sta_corners({
        **_metrics(nom_tt_025C_3v30=(13.3, 0.4),
                   nom_ss_125C_3v00=(-2.5, 0.9),
                   nom_ff_n40C_3v60=(float("inf"), 1e30)),
        "timing__setup__ws": 7.9, "design__instance__count": 52})
    assert got == {
        "nom_tt_025C_3v30": {"setup_ws": 13.3, "hold_ws": 0.4},
        "nom_ss_125C_3v00": {"setup_ws": -2.5, "hold_ws": 0.9},
        # no constrained path: OpenSTA reports inf / 1e30, read as unknown
        "nom_ff_n40C_3v60": {"setup_ws": None, "hold_ws": None}}
    assert check_synth.sta_corners({"timing__setup__ws": 1.0}) == {}
    assert check_synth.sta_corners(_metrics(c=("x", None))) == {
        "c": {"setup_ws": None, "hold_ws": None}}


TT, SS, FF = "nom_tt_025C_3v30", "nom_ss_125C_3v00", "nom_ff_n40C_3v60"


def _corners(tt, ss, ff):
    return {k: {"setup_ws": v, "hold_ws": 0.1}
            for k, v in ((TT, tt), (SS, ss), (FF, ff))}


def test_setup_slack_is_an_error_only_at_the_typical_corner():
    assert check_synth.setup_violations(
        _corners(13.3, 7.9, 14.3), "t", "clk", 20, TT) == []
    # riscv's shape: ss misses by 53 ns pre-PnR and closes after routing
    v = check_synth.setup_violations(
        _corners(19.0, -52.7, 49.2), "t", "clk", 150, TT)
    assert [(x["kind"], x["severity"], x["refs"]) for x in v] == [
        ("synth_setup_unmet", "warning", [SS])]
    v = check_synth.setup_violations(
        _corners(-3.0, -9.0, None), "t", "clk", 20, TT)
    assert sorted((x["severity"], x["refs"][0]) for x in v) == [
        ("error", TT), ("warning", SS)]
    err = next(x for x in v if x["severity"] == "error")
    assert "3.000 ns" in err["msg"] and "clk at 20 ns" in err["msg"]


def test_setup_rule_refuses_when_the_typical_corner_is_missing():
    with pytest.raises(check_synth.CheckError, match="no corner"):
        check_synth.setup_violations(
            {SS: {"setup_ws": 1.0, "hold_ws": 0.0}}, "t", "clk", 20, TT)


def _tt_counter8(tmp_path: Path, period_ns=None) -> Path:
    import faults
    ws = faults.make_scratch_workspace(
        tmp_path, REPO / "corpus" / "vde" / "counter8", "vde", "counter8")
    if period_ns is not None:
        path = ws / "spec" / "spec.yaml"
        spec = _yaml.safe_load(path.read_text(encoding="utf-8"))
        spec["clock"]["period_ns"] = period_ns
        path.write_text(_yaml.safe_dump(spec, sort_keys=False),
                        encoding="utf-8")
    return ws


@pytest.mark.slow
def test_tt_block_synths_with_librelane_and_reports_corners(tmp_path, capsys):
    ws = _tt_counter8(tmp_path)
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["recipe"] == "librelane" and out["frontend"] == "librelane"
    assert out["std_cell"]["source"] == "tt_template"
    assert out["cell_count"] > 0 and out["area"] > 0
    assert set(out["corners"]) == {TT, SS, FF}
    assert all(c["setup_ws"] > 0 for c in out["corners"].values())
    wrapper = out["netlist"]
    assert wrapper.startswith("synth/tt_um_") and (ws / wrapper).is_file()
    assert (ws / out["run_dir"]).is_dir()


@pytest.mark.slow
def test_tt_block_on_a_clock_no_harden_meets_fails_by_name(tmp_path, capsys):
    ws = _tt_counter8(tmp_path, period_ns=0.5)
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    errs = [v for v in out["violations"] if v["severity"] == "error"]
    assert [(v["kind"], v["refs"]) for v in errs] == [
        ("synth_setup_unmet", [TT])]
    assert out["corners"][TT]["setup_ws"] < 0


# ---- run_librelane's refusals, on a fake LibreLane run (no tools) -------

def _fake_librelane(tmp_path: Path, monkeypatch, *, log=True, stat=True,
                    netlist=True, metrics=None, failed=()):
    """counter8's spec in a workspace whose check_harden.run writes only the
    files asked for; returns (ws, spec)."""
    import check_harden
    import ttlib
    spec_text = (REPO / "corpus" / "vde" / "counter8" /
                 "spec.yaml").read_text(encoding="utf-8")
    spec = _yaml.safe_load(spec_text)
    ws = tmp_path / "ws"
    (ws / "spec").mkdir(parents=True)
    (ws / "spec" / "spec.yaml").write_text(spec_text, encoding="utf-8")
    std = check_synth.tt_std_cell()
    root = tmp_path / "pdk"
    lib = check_synth.liberty_path(root, std)
    lib.parent.mkdir(parents=True)
    lib.write_text("cell (gf180mcu_fd_sc_mcu7t5v0__dffrnq_1) {}\n",
                   encoding="utf-8")
    monkeypatch.setattr(check_synth, "toolchain_root", lambda: root)
    wrapper = ttlib.wrapper_name(spec)
    run_dir = ws / "synth" / "runs" / "synth"

    def fake_run(argv):
        step = run_dir / "06-yosys-synthesis"
        (step / "reports").mkdir(parents=True)
        if log:
            (step / "yosys-synthesis.log").write_text("ok\n")
        if stat:
            (step / "reports" / "stat.json").write_text(json.dumps(
                {"design": {"area": 10.0, "num_cells_by_type": {
                    "gf180mcu_fd_sc_mcu7t5v0__dffrnq_1": 8}}}))
        if netlist:
            (step / f"{wrapper}.nl.v").write_text("module x; endmodule\n")
            (step / f"{wrapper}.nl.v.json").write_text(json.dumps(
                {"modules": {wrapper: {"cells": {}, "netnames": {},
                 "attributes": {"src": f"{ws.resolve()}/rtl/x.v:1.1-2.2"}}}}))
        sta = run_dir / "12-openroad-staprepnr"
        sta.mkdir(parents=True)
        (sta / "state_out.json").write_text(json.dumps({"metrics": (
            _metrics(**{TT: (5.0, 0.1), SS: (1.0, 0.1), FF: (7.0, 0.1)})
            if metrics is None else metrics)}))
        return {"run_dir": str(run_dir), "violations": [
            check_synth.checklib.violation(
                "harden", "error", None, "flow", "flow_step_failed", [], m,
                "librelane") for m in failed]}, None
    monkeypatch.setattr(check_harden, "run", fake_run)
    return ws, spec


def _librelane(ws, spec):
    return check_synth.run_librelane(ws, spec, spec["top"], [], None)


def test_fake_librelane_run_passes_and_copies_the_netlist_aside(
        tmp_path, monkeypatch):
    import ttlib
    ws, spec = _fake_librelane(tmp_path, monkeypatch)
    out = _librelane(ws, spec)
    assert out["status"] == "pass" and not out["violations"], out
    wrapper = ttlib.wrapper_name(spec)
    assert out["netlist"] == f"synth/{wrapper}.nl.v"
    # synth/<wrapper>.v stays the wrapper RTL synth/config.json names
    assert not (ws / "synth" / f"{wrapper}.v").exists()
    nl = json.loads((ws / "synth" / f"{wrapper}.nl.json").read_text())
    # Yosys's absolute src paths come back workspace-relative
    assert nl["modules"][wrapper]["attributes"]["src"] == "rtl/x.v:1.1-2.2"


@pytest.mark.parametrize("missing,match", [
    ({"log": False}, "yosys-synthesis.log"),
    ({"stat": False}, "cell histogram"),
    ({"netlist": False}, "must_keep could not be checked"),
    ({"metrics": {}}, "no per-corner setup slack"),
    ({"metrics": _metrics(**{TT: (1e30, 1e30), SS: (1.0, 0.1)})},
     "no constrained setup path"),
])
def test_fake_librelane_run_missing_evidence_is_a_refusal(
        tmp_path, monkeypatch, missing, match):
    ws, spec = _fake_librelane(tmp_path, monkeypatch, **missing)
    with pytest.raises(check_synth.CheckError, match=match):
        _librelane(ws, spec)


def test_fake_librelane_run_that_stopped_reports_the_failed_step(
        tmp_path, monkeypatch):
    ws, spec = _fake_librelane(tmp_path, monkeypatch, log=False, stat=False,
                               netlist=False, metrics={},
                               failed=["Verilator.Lint failed"])
    out = _librelane(ws, spec)
    assert out["status"] != "pass"
    assert [v["kind"] for v in out["violations"]] == ["flow_step_failed"]


# ---- #531: a cell the spec's text names that the netlist never has -----

LIB7 = "gf180mcu_fd_sc_mcu7t5v0"
KNOWN_531 = {f"{LIB7}__{c}" for c in (
    "dffq_1", "dffrnq_2", "dffrnq_1", "hold", "antenna", "clkbuf_4",
    "filltie", "fillcap_4", "tieh", "dlya_1", "inv_1")}


def _ws_531(tmp_path: Path, md: str | None = None,
            yaml_extra: str = "") -> Path:
    ws = tmp_path / "ws"
    (ws / "spec").mkdir(parents=True)
    (ws / "spec" / "spec.yaml").write_text(
        f"top: top\n{yaml_extra or 'requirements: []'}\n", encoding="utf-8")
    if md is not None:
        (ws / "spec" / "spec.md").write_text(md, encoding="utf-8")
    return ws


def _doc_v(ws: Path, cells: dict[str, int]) -> list[dict]:
    spec = _yaml.safe_load((ws / "spec" / "spec.yaml").read_text())
    return check_synth.doc_cell_violations(ws, spec, KNOWN_531, cells)


def test_doc_cell_names_skip_layout_cells_and_driveless_short_names():
    names = check_synth.doc_cell_names(KNOWN_531)
    assert {"dffq_1", "dffrnq_2", "inv_1", f"{LIB7}__dffq_1",
            f"{LIB7}__hold"} <= names
    # a bare English word is only a cell in its full form
    assert "hold" not in names
    # cells only layout adds are never looked for, in either form
    for c in ("antenna", "clkbuf_4", "filltie", "fillcap_4", "tieh",
              "dlya_1"):
        assert c not in names and f"{LIB7}__{c}" not in names


def test_spec_md_naming_a_gone_cell_warns_once_with_file_and_line(tmp_path):
    ws = _ws_531(tmp_path, "# Shift stage\n\n"
                 "Each stage is a dffq_1, as the dffq_1 chain shows.\n")
    got = _doc_v(ws, {f"{LIB7}__dffrnq_2": 8})
    assert len(got) == 1, got
    v = got[0]
    assert (v["kind"], v["severity"], v["file"], v["line"]) == (
        "doc_cell_not_in_netlist", "warning", "spec/spec.md", 3)
    assert "dffq_1" in v["msg"] and v["cell"] == "dffq_1"


def test_spec_md_naming_the_cell_the_netlist_has_is_clean(tmp_path):
    ws = _ws_531(tmp_path, "Each stage is a dffrnq_2 "
                 f"({LIB7}__dffrnq_2).\n")
    assert _doc_v(ws, {f"{LIB7}__dffrnq_2": 8}) == []


def test_full_cell_name_is_caught_and_words_are_not(tmp_path):
    ws = _ws_531(tmp_path,
                 f"Uses {LIB7}__dffq_1 for the stage.\n"
                 "Hold the antenna at reset; clkbuf_4 and filltie are "
                 "layout's.\n"
                 "dffq_10 and my_dffq_1 and $dffq_1 are not cell names.\n")
    got = _doc_v(ws, {f"{LIB7}__dffrnq_2": 8})
    assert [(v["line"], v["cell"]) for v in got] == [
        (1, f"{LIB7}__dffq_1")]


def test_requirement_text_in_spec_yaml_names_its_line_and_id(tmp_path):
    ws = _ws_531(tmp_path, None, (
        "requirements:\n"
        "  - id: R1\n"
        "    text: the counter wraps\n"
        "    check: sim\n"
        "  - id: R2\n"
        "    text: >-\n"
        "      each stage holds its bit\n"
        "      in a dffq_1\n"
        "    check: sim\n"))
    got = _doc_v(ws, {f"{LIB7}__dffrnq_2": 8})
    assert len(got) == 1, got
    v = got[0]
    assert (v["file"], v["line"], v["cell"], v["refs"]) == (
        "spec/spec.yaml", 9, "dffq_1", ["R2", "dffq_1"])
    assert "R2" in v["msg"]


def test_a_listed_macro_cell_counts_as_present(tmp_path):
    ws = _ws_531(tmp_path, "The inverter is an inv_1 macro.\n",
                 f"requirements: []\nmacros:\n  - cell: {LIB7}__inv_1\n")
    assert _doc_v(ws, {f"{LIB7}__dffrnq_2": 8}) == []
    # without the macro entry it is stale
    ws2 = _ws_531(tmp_path / "b", "The inverter is an inv_1 macro.\n")
    assert [v["cell"] for v in _doc_v(ws2, {f"{LIB7}__dffrnq_2": 8})] \
        == ["inv_1"]


@pytest.mark.parametrize("named,warns", [("dffq_1", 1), ("dffrnq_1", 0)])
def test_fake_librelane_doc_cell_warning_leaves_the_gate_passing(
        tmp_path, monkeypatch, named, warns):
    ws, spec = _fake_librelane(tmp_path, monkeypatch)
    lib = check_synth.liberty_path(tmp_path / "pdk",
                                   check_synth.tt_std_cell())
    lib.write_text(lib.read_text() + f"cell ({LIB7}__dffq_1) {{}}\n")
    (ws / "spec" / "spec.md").write_text(
        f"The count register is eight {named}.\n", encoding="utf-8")
    out = _librelane(ws, spec)
    assert [(v["kind"], v["severity"], v["line"]) for v in out["violations"]] \
        == [("doc_cell_not_in_netlist", "warning", 1)] * warns, out
    assert gate.evaluate("synth", _synth_gate_row(), out)["status"] == "pass"


DFFRNQ2_V = """\
module top (input wire clk, input wire rst_n, input wire d,
            output wire q);
  gf180mcu_fd_sc_mcu9t5v0__dffrnq_2 r0 (.D(d), .CLK(clk), .RN(rst_n),
                                       .Q(q));
endmodule
"""


@pytest.mark.slow
@pytest.mark.parametrize("named,warns", [("dffq_1", 1), ("dffrnq_2", 0)])
def test_spec_md_cell_against_real_synth(tmp_path, capsys, named, warns):
    ws = make_ws(tmp_path, DFFRNQ2_V)
    (ws / "spec" / "spec.md").write_text(
        f"# Stage\n\nThe stage is one {named}.\n", encoding="utf-8")
    code = check_synth.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    doc = [v for v in out["violations"]
           if v["kind"] == "doc_cell_not_in_netlist"]
    assert len(doc) == warns, out
    assert len(out["violations"]) == warns, out
    assert code == (1 if warns else 0), out
    if warns:
        assert (doc[0]["file"], doc[0]["line"]) == ("spec/spec.md", 3)
    assert gate.evaluate("synth", _synth_gate_row(), out)["status"] == "pass"
