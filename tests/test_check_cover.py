"""engine/scripts/check_cover.py: the cover gate (docs/design.md 1.5's
`cover` row, "### M3."). Runs the REAL cocotb tests over the VERILATOR
simulator (--coverage) through the eda image - not hermetic, needs the eda
image, and the slowest gate in this file (a verilator build per test) so
kept to a small design."""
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

import check_cover  # noqa: E402
import gate  # noqa: E402
import yaml as _yaml  # noqa: E402

GATES_YAML = ENGINE / "reference" / "gates.yaml"


def _cover_gate_row():
    rows = _yaml.safe_load(GATES_YAML.read_text(encoding="utf-8"))["gates"]["vde"]
    return rows["cover"]


RTL = """\
module top (input wire clk, input wire rst, output reg [3:0] count);
  always @(posedge clk) count <= rst ? 4'd0 : count + 4'd1;
endmodule
"""

# gates.yaml's own named fault for `cover`: "an unreachable state" - the
# extra branch's guard contradicts itself, so no test (however thorough)
# can ever reach it.
RTL_UNREACHABLE = """\
module top (input wire clk, input wire rst, output reg [3:0] count);
  always @(posedge clk) begin
    if (rst)
      count <= 4'd0;
    else if (rst && !rst)
      count <= 4'hA;
    else
      count <= count + 4'd1;
  end
endmodule
"""

TB = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

@cocotb.test()
async def test_counts_every_cycle(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    await FallingEdge(dut.clk)
    dut.rst.value = 1
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    prev = int(dut.count.value)
    for _ in range(20):
        await FallingEdge(dut.clk)
        cur = int(dut.count.value)
        assert cur == (prev + 1) % 16
        prev = cur
"""


def make_ws(tmp_path: Path, rtl_text: str) -> Path:
    ws = tmp_path / "ws"
    (ws / "rtl").mkdir(parents=True)
    (ws / "spec").mkdir(parents=True)
    (ws / "tb").mkdir(parents=True)
    (ws / "log").mkdir(parents=True)
    (ws / "rtl" / "top.v").write_text(rtl_text, encoding="utf-8")
    (ws / "spec" / "spec.yaml").write_text(
        "top: top\nrequirements: []\n", encoding="utf-8")
    (ws / "tb" / "test_top.py").write_text(TB, encoding="utf-8")
    return ws


@pytest.mark.slow
def test_full_coverage_passes(tmp_path, capsys):
    ws = make_ws(tmp_path, RTL)
    code = check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["status"] == "pass"
    assert out["line_pct"] == 100.0
    assert out["toggle_pct"] == 100.0
    # simdiff (#86): both simulators ran the one test and agree
    sd = out["simdiff"]
    assert sd["agree"] is True
    assert {s: r["result"] for s, r in
            sd["tests"]["test_counts_every_cycle"].items()} == {
        "icarus": "pass", "verilator": "pass"}
    assert all(sd["runs"][s]["wall_s"] > 0 and sd["runs"][s]["cpu_s"] > 0
               for s in ("icarus", "verilator"))
    # coverage.dat must never linger in tb/ - it would flip tb's own
    # dir_text hash (invalidation.yaml) for sim/mutate/holdout too.
    assert not (ws / "tb" / "coverage.dat").exists()
    # no holdout/ tests: no merged block (#80c)
    assert out["merged"] is None


@pytest.mark.slow
def test_unreachable_state_fails_the_threshold(tmp_path, capsys):
    ws = make_ws(tmp_path, RTL_UNREACHABLE)
    code = check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    errors = {v["kind"] for v in out["violations"] if v["severity"] == "error"}
    assert "line_coverage_below_threshold" in errors
    infos = {v["kind"] for v in out["violations"] if v["severity"] == "info"}
    assert "line_not_covered" in infos
    gate_result = gate.evaluate("cover", _cover_gate_row(), out)
    assert gate_result["status"] == "fail"


def test_exclusion_removes_a_point_from_the_denominator():
    # count_coverage() is the aggregation/threshold math on its own - pure,
    # no real verilator+cocotb build needed (tests/check.sh's own two-
    # minute budget, docs/design.md 1.1, is why this is not a third real
    # end-to-end run like the two above).
    per_file = {"top.v": {"line": {5: 3, 6: 0, 7: 3}, "toggle": {}}}
    violations, counts = check_cover.count_coverage(
        per_file, {"top.v"}, {"line": {}, "toggle": {}}, 95.0, 90.0)
    assert counts["line_pct"] < 95.0
    assert any(v["kind"] == "line_coverage_below_threshold" for v in violations)

    excludes = {"line": {("top.v", 6): "guard is intentionally dead, kept "
                         "for a future revision"}, "toggle": {}}
    violations2, counts2 = check_cover.count_coverage(
        per_file, {"top.v"}, excludes, 95.0, 90.0)
    assert counts2["line_pct"] == 100.0
    assert counts2["line_total"] == 2  # the excluded line drops out entirely
    assert violations2 == []


# #80: a state machine whose tests enter every state and flip every bit,
# but never take the RUN->IDLE abort - line and toggle are both 100%.
RTL_FSM_SKIPPED_ARC = """\
module top (input wire clk, input wire rst, input wire go, input wire stop,
            output reg [1:0] state);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
  always @(posedge clk) begin
    if (rst) state <= IDLE;
    else case (state)
      IDLE: state <= go ? RUN : IDLE;
      RUN: state <= stop ? IDLE : DONE;
      DONE: state <= HOLD;
      HOLD: state <= IDLE;
    endcase
  end
endmodule
"""

TB_FSM = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

@cocotb.test()
async def test_walks_every_state(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.go.value = 0
    dut.stop.value = 1
    dut.rst.value = 1
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    await FallingEdge(dut.clk)
    for _ in range(3):
        dut.go.value = 1
        await FallingEdge(dut.clk)       # IDLE -> RUN (stop drops below)
        dut.go.value = 0
        dut.stop.value = 0
        await FallingEdge(dut.clk)       # RUN -> DONE
        dut.stop.value = 1              # stop toggles, but only in DONE/HOLD/IDLE
        await FallingEdge(dut.clk)       # DONE -> HOLD
        await FallingEdge(dut.clk)       # HOLD -> IDLE
        await FallingEdge(dut.clk)       # IDLE -> IDLE
        assert int(dut.state.value) == 0
"""

# #80: `a && b` evaluated only while en is high, and b is held high
# whenever en is - b toggles, the line runs, yet b never decides y.
RTL_EXPR_TERM = """\
module top (input wire clk, input wire en, input wire a, input wire b,
            output reg y);
  always @(posedge clk) if (en) y <= a && b;
endmodule
"""

TB_EXPR = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

@cocotb.test()
async def test_and_gate(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    for en, a, b in [(0, 0, 0), (1, 0, 1), (1, 1, 1), (0, 1, 0), (1, 0, 1),
                     (1, 1, 1), (0, 0, 0)]:
        dut.en.value, dut.a.value, dut.b.value = en, a, b
        await FallingEdge(dut.clk)
        if en:
            assert int(dut.y.value) == (a & b)
"""


def _errors_and_infos(out):
    return ({v["kind"]: v for v in out["violations"] if v["severity"] == "error"},
            [v for v in out["violations"] if v["severity"] == "info"])


@pytest.mark.slow
def test_fsm_skipped_transition_fails_naming_it(tmp_path, capsys):
    ws = make_ws(tmp_path, RTL_FSM_SKIPPED_ARC)
    (ws / "tb" / "test_top.py").write_text(TB_FSM, encoding="utf-8")
    code = check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    # line and toggle alone would have passed this suite
    assert out["line_pct"] == 100.0 and out["toggle_pct"] == 100.0
    errors, infos = _errors_and_infos(out)
    assert set(errors) == {"fsm_coverage_below_threshold"}, errors
    assert "top.state::RUN->IDLE" in errors["fsm_coverage_below_threshold"]["msg"]
    arcs = [v["label"] for v in infos if v["kind"] == "fsm_arc_not_covered"]
    assert arcs == ["top.state::RUN->IDLE"]
    assert not any(v["kind"] == "fsm_state_not_covered" for v in infos)
    assert gate.evaluate("cover", _cover_gate_row(), out)["status"] == "fail"

    # the owner's reasoned exclusion of that one arc passes the gate
    (ws / "rtl" / "cover_exclude.yaml").write_text(
        "- file: top.v\n  line: 6\n  label: top.state::RUN->IDLE\n"
        "  reason: the stop arc is covered by the system test, not this block's\n",
        encoding="utf-8")
    code = check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["fsm_pct"] == 100.0


# #524: one 4-state machine. Written as an else-if chain per state
# Verilator extracts no arc at all (fsmlib counts them); as one ?: per
# state it extracts every one.
_FSM_HEAD = """\
module top (input wire clk, input wire rst, input wire go, input wire stop,
            output reg [1:0] state);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
  always @(posedge clk) begin
    if (rst) state <= IDLE;
    else case (state)
"""
_FSM_TAIL = """\
    endcase
  end
endmodule
"""
RTL_FSM_ELSE_IF = _FSM_HEAD + """\
      IDLE: if (go) state <= RUN; else if (stop) state <= IDLE; else state <= IDLE;
      RUN: if (stop) state <= IDLE; else if (go) state <= DONE; else state <= DONE;
      DONE: if (stop) state <= HOLD; else if (go) state <= HOLD; else state <= HOLD;
      HOLD: if (stop) state <= IDLE; else if (go) state <= IDLE; else state <= IDLE;
""" + _FSM_TAIL
RTL_FSM_CASE = _FSM_HEAD + """\
      IDLE: state <= go ? RUN : IDLE;
      RUN: state <= stop ? IDLE : DONE;
      DONE: state <= HOLD;
      HOLD: state <= IDLE;
""" + _FSM_TAIL

TB_FSM_ALL_ARCS = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

@cocotb.test()
async def test_takes_every_transition(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.go.value, dut.stop.value, dut.rst.value = 0, 0, 1
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    # (go, stop, state after the edge): every state, every transition
    for go, stop, want in [(0, 0, 0), (1, 0, 1), (0, 1, 0), (1, 0, 1),
                           (0, 0, 2), (0, 0, 3), (0, 0, 0)]:
        dut.go.value, dut.stop.value = go, stop
        await FallingEdge(dut.clk)
        assert int(dut.state.value) == want
"""


# the same suite without the one stop in RUN: RUN->IDLE is never taken
TB_FSM_NO_ABORT = TB_FSM_ALL_ARCS.replace("(0, 1, 0), (1, 0, 1),", "")

# `if (!stop)`: Verilator turns it round after it placed the two counters
RTL_FSM_NEGATED = _FSM_HEAD + """\
      IDLE: if (go) state <= RUN;
      RUN: if (!stop) state <= DONE; else state <= IDLE;
      DONE: if (!stop) state <= HOLD; else state <= HOLD;
      HOLD: state <= IDLE;
""" + _FSM_TAIL

RTL_FSM_TWO_BLOCK = """\
module top (input wire clk, input wire rst, input wire go, input wire stop,
            output reg [1:0] state);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
  reg [1:0] nxt;
  always @(posedge clk) if (rst) state <= IDLE; else state <= nxt;
  always @* begin
    nxt = state;
    case (state)
      IDLE: if (go) nxt = RUN;
      RUN: if (stop) nxt = IDLE; else if (go) nxt = DONE; else nxt = DONE;
      DONE: nxt = HOLD;
      HOLD: nxt = IDLE;
    endcase
  end
endmodule
"""

# RUN's other exit is computed, so nothing can count it
RTL_FSM_COMPUTED = _FSM_HEAD + """\
      IDLE: if (go) state <= RUN;
      RUN: if (stop) state <= IDLE; else state <= state + 2'd1;
      DONE: state <= HOLD;
      HOLD: state <= IDLE;
""" + _FSM_TAIL


def _cover(tmp_path, capsys, rtl, tb):
    ws = make_ws(tmp_path, rtl)
    (ws / "tb" / "test_top.py").write_text(tb, encoding="utf-8")
    check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    return ws, out, gate.evaluate("cover", _cover_gate_row(), out)["status"]


@pytest.mark.slow
@pytest.mark.parametrize("rtl", [
    RTL_FSM_ELSE_IF, RTL_FSM_NEGATED, RTL_FSM_TWO_BLOCK],
    ids=["else_if", "negated", "two_block"])
def test_hidden_transition_never_taken_fails_naming_it(tmp_path, capsys, rtl):
    # Verilator's own fsm coverage reads 100% on both suites
    _, out, status = _cover(tmp_path / "all", capsys, rtl, TB_FSM_ALL_ARCS)
    kinds = {v["kind"] for v in out["violations"]}
    assert not {k for k in kinds if k.startswith("fsm_")}, out
    # 4 states, the reset, and the 5 transitions out of them
    assert (out["fsm_covered"], out["fsm_total"]) == (10, 10)
    assert status == "pass", out

    _, out, status = _cover(tmp_path / "skip", capsys, rtl, TB_FSM_NO_ABORT)
    errors, infos = _errors_and_infos(out)
    assert "fsm_coverage_below_threshold" in errors, errors
    assert [v["label"] for v in infos if v["kind"] == "fsm_arc_not_covered"] \
        == ["top.state::RUN->IDLE"]
    assert (out["fsm_covered"], out["fsm_total"]) == (9, 10)
    assert status == "fail"


@pytest.mark.slow
def test_uncountable_transition_fails_until_excluded_with_a_reason(
        tmp_path, capsys):
    ws, out, status = _cover(tmp_path, capsys, RTL_FSM_COMPUTED,
                             TB_FSM_ALL_ARCS)
    errors, _ = _errors_and_infos(out)
    assert set(errors) == {"fsm_arcs_not_seen"}, errors
    blind = errors["fsm_arcs_not_seen"]
    assert blind["states"] == ["RUN"]
    assert status == "fail"

    (ws / "rtl" / "cover_exclude.yaml").write_text(
        f"- file: top.v\n  line: {blind['line']}\n  label: RUN\n"
        "  reason: the computed exit has its own assertion in tb\n",
        encoding="utf-8")
    check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert _errors_and_infos(out)[0] == {}, out
    assert gate.evaluate("cover", _cover_gate_row(), out)["status"] == "pass"


# The same machine in the forms neither Verilator nor fsmlib can follow.
_TOP = """\
module top (input wire clk, input wire rst, input wire go, input wire stop,
            output wire [1:0] state);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
"""
_ONE_HOT = _TOP + """\
  reg [3:0] s, n;
  assign state = {s[3] | s[2], s[3] | s[1]};
"""
RTL_FSM_NOT_FOLLOWED = {
    "if_chain": _TOP + """\
  reg [1:0] s;
  assign state = s;
  always @(posedge clk)
    if (rst) s <= IDLE;
    else if (s == IDLE) begin if (go) s <= RUN; end
    else if (s == RUN) begin if (stop) s <= IDLE; else s <= DONE; end
    else if (s == DONE) s <= HOLD;
    else s <= IDLE;
endmodule
""",
    "one_hot": _ONE_HOT + """\
  always @(posedge clk)
    if (rst) s <= 4'b0001;
    else case (1'b1)
      s[0]: if (go) s <= 4'b0010;
      s[1]: if (stop) s <= 4'b0001; else s <= 4'b0100;
      s[2]: s <= 4'b1000;
      s[3]: s <= 4'b0001;
    endcase
endmodule
""",
    "one_hot_by_bits": _ONE_HOT + """\
  always @(posedge clk) if (rst) s <= 4'b0001; else s <= n;
  always @* begin
    n = 4'b0000;
    case (1'b1)
      s[0]: if (go) n[1] = 1'b1; else n[0] = 1'b1;
      s[1]: if (stop) n[0] = 1'b1; else n[2] = 1'b1;
      s[2]: n[3] = 1'b1;
      s[3]: n[0] = 1'b1;
    endcase
  end
endmodule
""",
    "function": _TOP + """\
  reg [1:0] s;
  assign state = s;
  function [1:0] next(input [1:0] now, input g, input h);
    case (now)
      IDLE: next = g ? RUN : IDLE;
      RUN: next = h ? IDLE : DONE;
      DONE: next = HOLD;
      default: next = IDLE;
    endcase
  endfunction
  always @(posedge clk) if (rst) s <= IDLE; else s <= next(s, go, stop);
endmodule
""",
    "wires": _TOP + """\
  reg [1:0] s;
  assign state = s;
  wire idle = state == IDLE, run = state == RUN, done = state == DONE;
  wire [1:0] n = idle ? (go ? RUN : IDLE) : run ? (stop ? IDLE : DONE)
                 : done ? HOLD : IDLE;
  always @(posedge clk) if (rst) s <= IDLE; else s <= n;
endmodule
""",
}


@pytest.mark.slow
@pytest.mark.parametrize("form", sorted(RTL_FSM_NOT_FOLLOWED))
def test_a_machine_in_a_form_nobody_follows_is_named(tmp_path, capsys, form):
    rtl = RTL_FSM_NOT_FOLLOWED[form]
    ws, out, status = _cover(tmp_path, capsys, rtl, TB_FSM_NO_ABORT)
    errors, _ = _errors_and_infos(out)
    named = errors["fsm_not_followed"]
    line = next(i for i, t in enumerate(rtl.splitlines(), 1)
                if t.startswith("  reg "))
    assert (named["fsm"], named["label"], named["line"]) == ("top.s", "s",
                                                             line)
    assert status == "fail"

    (ws / "rtl" / "cover_exclude.yaml").write_text(
        f"- file: top.v\n  line: {line}\n  label: s\n"
        "  reason: each exit has its own assertion in tb\n",
        encoding="utf-8")
    check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert "fsm_not_followed" not in _errors_and_infos(out)[0]


# More forms, read off the elaborated tree alone: a build and a run each would
# only repeat what the test above shows. {form: (registers named, design)}
_IO = ("(input wire clk, input wire rst, input wire go, input wire stop,\n"
       "            input wire [3:0] d, output wire [3:0] o);\n")
FORMS_NAMED = {
    "package_function": (["s"], """\
package pk;
  function automatic [1:0] nx(input [1:0] c, input go);
    if (c == 2'd0) nx = go ? 2'd1 : 2'd0;
    else if (c == 2'd1) nx = 2'd2;
    else nx = 2'd0;
  endfunction
endpackage
module top """ + _IO + """\
  reg [1:0] s;
  assign o = {2'b0, s};
  always @(posedge clk) if (rst) s <= 2'd0; else s <= pk::nx(s, go);
endmodule
"""),
    "task_input": (["s"], "module top " + _IO + """\
  reg [1:0] s;
  assign o = {2'b0, s};
  task jump(input [1:0] x); s <= x; endtask
  always @(posedge clk)
    if (rst) s <= 2'd0;
    else if (s == 2'd0) begin if (go) jump(2'd1); end
    else if (s == 2'd1) jump(2'd2);
    else jump(2'd0);
endmodule
"""),
    "task_output": (["s"], "module top " + _IO + """\
  reg [1:0] s, n;
  assign o = {2'b0, s};
  task step(input [1:0] c, output [1:0] x);
    if (c == 2'd0) x = go ? 2'd1 : 2'd0;
    else if (c == 2'd1) x = 2'd2;
    else x = 2'd0;
  endtask
  always @* step(s, n);
  always @(posedge clk) if (rst) s <= 2'd0; else s <= n;
endmodule
"""),
    "compare_helper": (["s"], "module top " + _IO + """\
  reg [1:0] s;
  assign o = {2'b0, s};
  function in(input [1:0] x); in = s == x; endfunction
  always @(posedge clk)
    if (rst) s <= 2'd0;
    else if (in(2'd0)) begin if (go) s <= 2'd1; end
    else if (in(2'd1)) s <= 2'd2;
    else s <= 2'd0;
endmodule
"""),
    "case_with_inputs": (["s"], "module top " + _IO + """\
  reg [1:0] s;
  assign o = {2'b0, s};
  always @(posedge clk)
    if (rst) s <= 2'd0;
    else casez ({s, go, stop})
      4'b00_1?: s <= 2'd1;
      4'b01_?0: s <= 2'd2;
      default: s <= 2'd0;
    endcase
endmodule
"""),
    "alias_in_a_generated_lane": (["c[0].s"], "module top " + _IO + """\
  for (genvar g = 0; g < 2; g++) begin : c
    wire [1:0] st;
    logic [1:0] s;
    assign st = s;
    assign o[2*g+:2] = st;
    always_ff @(posedge clk)
      if (rst) s <= 0;
      else if (st == 0) begin if (d[g]) s <= 1; end
      else if (st == 1) s <= 2;
      else s <= 0;
  end
endmodule
"""),
    "name_used_again_in_a_block": (["s"], "module top " + _IO + """\
  logic [1:0] s;
  assign o[1:0] = s;
  always_ff @(posedge clk)
    if (rst) s <= 0;
    else if (s == 0) begin if (go) s <= 1; end
    else if (s == 1) s <= 2;
    else s <= 0;
  if (1) begin : g
    logic [1:0] s;
    assign o[3:2] = s;
    always_ff @(posedge clk) s <= d[1:0];
  end
endmodule
"""),
    "next_state_in_a_block_local": (["s"], "module top " + _IO + """\
  logic [1:0] s;
  assign o = {2'b0, s};
  always_ff @(posedge clk) begin
    automatic logic [1:0] n = s;
    if (s == 0 && go) n = 1;
    else if (s == 1) n = 2;
    else if (s == 2) n = 0;
    if (rst) n = 0;
    s <= n;
  end
endmodule
"""),
    "state_kept_in_a_block_local": (["st"], "module top " + _IO + """\
  logic q;
  assign o = {3'b0, q};
  always @(posedge clk) begin : b
    static logic [1:0] st = 0;
    if (st == 0 && go) st = 1;
    else if (st == 1 && stop) st = 2;
    else if (st == 2) st = 0;
    q <= st == 2;
  end
endmodule
"""),
    "blocking_two_process": (["s"], "module top " + _IO + """\
  reg [1:0] s, n;
  assign o = {2'b0, s};
  always @(posedge clk) if (rst) s = 0; else s = n;
  always @* begin
    n = s;
    if (s == 0 && go) n = 1;
    else if (s == 1 && stop) n = 2;
    else if (s == 2) n = 0;
  end
endmodule
"""),
    "next_state_with_a_starting_value": (["s"], "module top " + _IO + """\
  logic [1:0] s, n = 0;
  assign o = {2'b0, s};
  always_ff @(posedge clk) begin
    n = s;
    if (s == 0 && go) n = 1;
    else if (s == 1) n = 2;
    else if (s == 2) n = 0;
    if (rst) n = 0;
    s <= n;
  end
endmodule
"""),
    "next_state_somebody_else_reads": (["s"], "module top " + _IO + """\
  logic [1:0] s, n;
  assign o = {n, s};
  always_ff @(posedge clk) begin
    n = s;
    if (s == 0 && go) n = 1;
    else if (s == 1) n = 2;
    else if (s == 2) n = 0;
    if (rst) n = 0;
    s <= n;
  end
endmodule
"""),
    "one_temporary_in_two_blocks": (["s", "t"], "module top " + _IO + """\
  reg [1:0] s, t, n;
  assign o = {t, s};
  always @(posedge clk) begin
    n = rst ? 0 : s == 0 ? (go ? 1 : 0) : s == 1 ? 2 : 0;
    s <= n;
  end
  always @(posedge clk) begin
    n = rst ? 0 : t == 0 ? (stop ? 1 : 0) : t == 1 ? 2 : 0;
    t <= n;
  end
endmodule
"""),
    "next_state_a_task_gives_back": (["s"], "module top " + _IO + """\
  reg [1:0] s, n;
  assign o = {2'b0, s};
  task step(input [1:0] a, output [1:0] b);
    b = a == 0 ? (go ? 1 : 0) : a == 1 ? 2 : 0;
  endtask
  always @(posedge clk) begin
    step(s, n);
    if (rst) n = 0;
    s <= n;
  end
endmodule
"""),
    "package_function_with_the_same_name_inside": (["s"], """\
package pk;
  function automatic [1:0] step(input [1:0] n, input go);
    return n == 0 ? (go ? 1 : 0) : n == 1 ? 2 : 0;
  endfunction
endpackage
module top """ + _IO + """\
  reg [1:0] s, n;
  assign o = {2'b0, s};
  always @(posedge clk) begin
    n = pk::step(s, go);
    if (rst) n = 0;
    s <= n;
  end
endmodule
"""),
    "one_register_in_and_out_of_a_task": (["s"], "module top " + _IO + """\
  reg [1:0] s;
  assign o = {2'b0, s};
  task step(input [1:0] a, output [1:0] b);
    b = a == 0 ? (go ? 1 : 0) : a == 1 ? 2 : 0;
  endtask
  always @(posedge clk) if (rst) s = 0; else step(s, s);
endmodule
"""),
    "one_hot_set_with_a_blocking_assignment": (["s"], "module top " + _IO + """\
  reg [2:0] s, n;
  assign o = {1'b0, s};
  always @* begin
    n = 0;
    if (s[0]) begin if (go) n[1] = 1; else n[0] = 1; end
    if (s[1]) n[2] = 1;
    if (s[2]) n[0] = 1;
  end
  always @(posedge clk) if (rst) s = 1; else s = n;
endmodule
"""),
    "lanes_that_differ": (["c[1].g.s"], "module top " + _IO + """\
  for (genvar i = 0; i < 2; i++) begin : c
    if (i == 0) begin : g
      logic [1:0] s;
      assign o[1:0] = s;
      always_ff @(posedge clk)
        if (rst) s <= 0;
        else case (s)
          0: if (go) s <= 1;
          1: s <= 2;
          default: s <= 0;
        endcase
    end else begin : g
      logic [1:0] s;
      assign o[3:2] = s;
      always_ff @(posedge clk)
        if (rst) s <= 0;
        else if (s == 0) begin if (stop) s <= 1; end
        else if (s == 1) s <= 2;
        else s <= 0;
    end
  end
endmodule
"""),
    "state_a_case_does_not_always_set": (["s"], "module top " + _IO + """\
  reg [1:0] s, q;
  assign o = {2'b0, q};
  always @(posedge clk) begin
    case (d[1:0]) 3'd0, 3'd1: s = 1; 3'd2, 3'd4: s = 2; endcase
    if (s == 1 && go) s = 2;
    else if (s == 2 && stop) s = 0;
    else if (s == 0) s = 1;
    q <= s;
  end
endmodule
"""),
}
NO_MACHINE = {
    "clock_12h_24h": """\
  reg [4:0] h;
  assign o = h[3:0];
  always @(posedge clk)
    if (rst) h <= 5'd0;
    else if (go) h <= stop ? (h == 5'd23 ? 5'd0 : h + 5'd1)
                           : (h == 5'd12 ? 5'd1 : h + 5'd1);
    else h <= stop ? (h == 5'd0 ? 5'd23 : h - 5'd1)
                   : (h == 5'd1 ? 5'd12 : h - 5'd1);
endmodule
""",
    "up_down_through_a_load_mux": """\
  reg [3:0] q;
  assign o = q;
  wire [3:0] base = stop ? d : q;
  wire [3:0] step = go ? 4'd1 : 4'hf;
  wire [3:0] n = base + step;
  always @(posedge clk)
    if (rst) q <= 4'd0;
    else if (go && q == 4'd9) q <= 4'd0;
    else if (!go && q == 4'd0) q <= 4'd9;
    else q <= n;
endmodule
""",
    "incrementer_in_a_submodule": """\
  reg [3:0] q;
  assign o = q;
  wire [3:0] n;
  inc u_inc (.a(q), .y(n));
  always @(posedge clk)
    if (rst) q <= 4'd0;
    else if (stop && q == 4'd5) q <= 4'd0;
    else if (q == 4'd9) q <= 4'd5;
    else q <= n;
endmodule
module inc (input wire [3:0] a, output wire [3:0] y);
  assign y = a + 4'd1;
endmodule
""",
    "temporary_in_a_clocked_block": """\
  reg [1:0] sel;
  reg [3:0] q;
  assign o = q;
  always @(posedge clk) begin
    sel = 2'd0;
    if (go) sel = 2'd1; else if (stop) sel = 2'd2;
    if (sel == 2'd0 && d[0]) sel = 2'd3;
    q <= rst ? 4'd0 : d >> sel;
  end
endmodule
""",
    "lane_counter_that_starts_at_its_own_number": """\
  wire [7:0] all;
  assign o = all[3:0] ^ all[7:4];
  for (genvar g = 0; g < 4; g++) begin : lane
    logic [1:0] cnt;
    assign all[2*g+:2] = cnt;
    always_ff @(posedge clk)
      if (rst) cnt <= g;
      else if (cnt == g && go) cnt <= 0;
      else cnt <= cnt + 1;
  end
endmodule
""",
    "same_name_in_two_blocks": """\
  if (1) begin : rx
    logic [1:0] mode;
    logic b;
    wire busy = mode == 1 || mode == 2;
    assign o[1:0] = mode ^ {1'b0, b};
    always_ff @(posedge clk) begin
      b <= busy;
      if (!busy | stop) mode <= d[1:0];
    end
  end
  if (1) begin : tx
    logic [1:0] mode;
    assign o[3:2] = mode;
    always_ff @(posedge clk)
      if (rst) mode <= 0;
      else if (go) mode <= 1;
      else if (stop) mode <= 2;
  end
endmodule
""",
    "temporary_declared_in_the_block": """\
  logic [3:0] q;
  assign o = q;
  always_ff @(posedge clk) begin
    automatic logic [1:0] sel = 0;
    if (go) sel = 1; else if (stop) sel = 2;
    if (sel == 0 && d[0]) sel = 3;
    q <= d >> sel;
  end
endmodule
""",
    "temporary_set_on_each_path": """\
  logic [2:0] sel, pick;
  logic [3:0] q, r;
  assign o = q ^ r;
  always_ff @(posedge clk) begin
    if (go) sel = 1; else if (stop) sel = 2; else sel = 0;
    if (sel == 0) sel = 3;
    q <= d >> sel;
  end
  always_ff @(posedge clk) begin
    case (d[1:0]) 0: pick = 1; 1: pick = 2; default: pick = 0; endcase
    if (pick == 2) pick = 1;
    r <= d >> pick;
  end
endmodule
""",
    "temporary_with_a_starting_value": """\
  reg [1:0] t = 0;
  reg [3:0] q;
  assign o = q;
  always @(posedge clk) begin
    t = 0;
    if (go) t = 1; else if (stop) t = 2;
    if (t == 0 && d[0]) t = 3;
    q <= d >> t;
  end
endmodule
""",
    "followed_beside_a_block_with_the_same_name_inside": """\
  reg [1:0] a, b;
  assign o = {a, b};
  always @(posedge clk) begin: tx
    reg [1:0] state;
    if (rst) state <= 0;
    else case (state)
      0: if (go) state <= 1;
      1: state <= 2;
      default: state <= 0;
    endcase
    a <= state;
  end
  always @(posedge clk) begin: sync
    reg [1:0] state;
    state <= d[1:0];
    b <= state;
  end
endmodule
""",
    "temporary_somebody_else_reads": """\
  reg [1:0] t;
  reg [1:0] q;
  assign o = {t, q};
  always @(posedge clk) begin
    t = 0;
    if (go) t = 1; else if (stop) t = 2;
    if (t == 0 && d[0]) t = 3;
    q <= d[3:2] >> t;
  end
endmodule
""",
    "temporary_set_by_a_task": """\
  reg [1:0] t;
  reg [3:0] q;
  assign o = q;
  task choose(input [1:0] a, output [1:0] b);
    b = a == 0 ? 2'd1 : 2'd2;
  endtask
  always @(posedge clk) begin
    choose(d[1:0], t);
    if (t == 1) q <= d;
  end
endmodule
""",
}


def _named(ws):
    src = ws / "rtl" / "top.v"
    sv = src.rename(src.with_suffix(".sv"))
    design = check_cover.read_design(ws, "top", [sv])
    return sorted(full.removeprefix("top.")
                  for full in design.unfollowed([]).values())


@pytest.mark.slow
@pytest.mark.parametrize("form", sorted(FORMS_NAMED))
def test_a_next_state_through_a_call_or_a_joined_case_is_named(tmp_path,
                                                               form):
    want, rtl = FORMS_NAMED[form]
    assert _named(make_ws(tmp_path, rtl)) == want


@pytest.mark.slow
@pytest.mark.parametrize("form", sorted(NO_MACHINE))
def test_a_register_that_only_counts_or_selects_is_not_named(tmp_path, form):
    assert _named(make_ws(tmp_path, "module top " + _IO
                          + NO_MACHINE[form])) == []


@pytest.mark.slow
def test_a_design_of_many_generated_blocks_is_read_quickly(tmp_path,
                                                           monkeypatch):
    # about 250 thousand nodes; 35 million if each block reads the module again
    ws = make_ws(tmp_path, "module top " + _IO + """\
  wire [3:0] r [256];
  assign o = r[{d, d}];
  for (genvar i = 0; i < 256; i++) begin : g
    reg [3:0] v;
    assign r[i] = v;
    always @(posedge clk)
      if (rst) v <= 0; else if (go && {d, d} == i) v <= d;
  end
endmodule
""")
    walked = 0
    walk = check_cover.fsmlib._walk

    def counting(node):
        nonlocal walked
        for n in walk(node):
            walked += 1
            yield n
    monkeypatch.setattr(check_cover.fsmlib, "_walk", counting)
    assert _named(ws) == []
    assert walked < 1_000_000


@pytest.mark.slow
def test_each_field_of_a_struct_is_named_and_excused_by_itself(tmp_path,
                                                               capsys):
    # the declaration is in a file top.sv includes, which nobody compiles by
    # name
    rtl = _TOP + f'`include "{tmp_path}/ws/rtl/regs.vh"\n' + """\
  assign state = r.tx ^ r.rx;
  always @(posedge clk)
    if (rst) r <= 4'd0;
    else begin
      case (r.tx)
        IDLE: if (go) r.tx <= RUN;
        RUN: r.tx <= DONE;
        default: r.tx <= IDLE;
      endcase
      if (r.rx == IDLE) begin if (stop) r.rx <= RUN; end
      else if (r.rx == RUN) r.rx <= DONE;
      else r.rx <= IDLE;
    end
endmodule
"""
    ws = make_ws(tmp_path, rtl)
    (ws / "rtl" / "top.v").rename(ws / "rtl" / "top.sv")
    (ws / "rtl" / "regs.vh").write_text(
        "  typedef struct packed {logic [1:0] tx; logic [1:0] rx;} r_t;\n"
        "  r_t r;\n", encoding="utf-8")
    (ws / "tb" / "test_top.py").write_text(
        TB_FSM_ALL_ARCS.replace("        assert int(dut.state.value) == want\n",
                                ""), encoding="utf-8")
    for excused, want in [("", ["r[1:0]", "r[3:2]"]),
                          ("- file: regs.vh\n  line: 2\n  label: r[3:2]\n"
                           "  reason: tb asserts each jump of tx\n",
                           ["r[1:0]"])]:
        (ws / "rtl" / "cover_exclude.yaml").write_text(excused,
                                                       encoding="utf-8")
        check_cover.main(["--workspace", str(ws)])
        out = json.loads(capsys.readouterr().out)
        named = [v for v in out["violations"]
                 if v["kind"] == "fsm_not_followed"]
        assert sorted(v["label"] for v in named) == want
        assert {(v["file"], v["line"]) for v in named} == {("regs.vh", 2)}


# Registers that compare themselves with constants, or are given several, and
# are no state machine; and one machine that is followed already.
RTL_NOT_AN_FSM = """\
module top (input wire clk, input wire rst, input wire go, input wire stop,
            output reg [1:0] state, output wire [3:0] o);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
  always @(posedge clk)
    if (rst) state <= IDLE;
    else case (state)
      IDLE: state <= go ? RUN : IDLE;
      RUN: state <= stop ? IDLE : DONE;
      DONE: state <= HOLD;
      HOLD: state <= IDLE;
    endcase
  reg [3:0] up, both, down, flags;
  reg [2:0] shift, grade;
  always @(posedge clk)
    if (rst) begin up <= 4'd0; both <= 4'd5; down <= 4'd9; end
    else begin
      up <= up == 4'd9 ? 4'd0 : up + 4'd1;
      if (go) both <= both == 4'd9 ? 4'd0 : both + 4'd1;
      else both <= both == 4'd0 ? 4'd9 : both - 4'd1;
      if (down == 4'd0) down <= 4'd9; else down <= down - 4'd1;
    end
  always @(posedge clk)
    if (rst) flags <= 4'd0;
    else begin
      if (go) flags[0] <= 1'b1;
      if (flags[0] && stop) flags[1] <= 1'b1;
      if (flags[1] && go) flags[2] <= 1'b1;
      if (flags[2] && stop) flags <= 4'd0;
    end
  always @(posedge clk) shift <= rst ? 3'd1 : {shift[1:0], shift[2]};
  always @(posedge clk)
    if (up < 4'd3) grade <= 3'd1;
    else if (up < 4'd6) grade <= 3'd2;
    else grade <= 3'd4;
  assign o = up ^ both ^ down ^ flags ^ {shift, 1'b0} ^ {1'b0, grade};
endmodule
"""


@pytest.mark.slow
def test_counters_flags_and_a_followed_machine_are_not_named(tmp_path, capsys):
    _, out, _ = _cover(tmp_path, capsys, RTL_NOT_AN_FSM, TB_FSM_ALL_ARCS)
    errors, _ = _errors_and_infos(out)
    assert not {"fsm_not_followed", "fsm_arcs_not_seen"} & set(errors), errors
    assert out["fsm_covered"] == out["fsm_total"] > 0


@pytest.mark.parametrize("text, line", [
    ("// verilator coverage_off", 1),
    ("\n//verilatorcoverage_off", 2),
    ("wire a; /*verilator\n coverage_off*/", 1),
    ("begin /*verilator coverage_block_off*/", 1),
    ("\n`verilator_config\ncoverage_off -file \"*\"\n`verilog", 2),
])
def test_a_comment_that_hides_lines_from_the_count_is_found(
        tmp_path, text, line):
    top = tmp_path / "rtl" / "top.v"
    top.parent.mkdir()
    top.write_text(text + "\n", encoding="utf-8")
    (hit,) = check_cover.coverage_off_findings(tmp_path, [top])
    assert (hit["kind"], hit["severity"], hit["file"], hit["line"]) == (
        "coverage_off_comment", "error", "rtl/top.v", line)


def test_text_that_hides_no_line_is_not_a_coverage_off(tmp_path):
    top = tmp_path / "rtl" / "top.v"
    top.parent.mkdir()
    top.write_text(
        "// verilator coverage_on\n// no verilator coverage_off here\n"
        "// verilator lint_off WIDTH\n"
        "initial $display(\"// verilator coverage_off\");\n"
        "wire coverage_off;\n", encoding="utf-8")
    assert check_cover.coverage_off_findings(tmp_path, [top]) == []


# four ways a jump can look taken, or be left out, when it is not. The suite
# never raises stop, and raises go halfway.
RTL_FSM_FOUR = """\
module top (input wire clk, input wire rst, input wire go, input wire stop,
            output reg [1:0] a, output reg [1:0] b, output reg [1:0] c,
            output reg [1:0] d, output reg [1:0] n);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
  localparam [1:0] STEP = 2'd1;
  localparam WAIT = 0, WORK = 1, OVER = 2;
  always @(posedge clk)
    if (rst) a <= IDLE;
    else case (a)
      IDLE: a <= RUN;
      RUN: a <= DONE;
      DONE, HOLD: if (go) a <= IDLE;
    endcase
  always @(posedge clk)
    if (rst) b <= IDLE;
    else begin
      case (b)
        IDLE: b <= RUN;
        RUN: b <= DONE;
        DONE: if (go) b <= HOLD; else b <= IDLE;
        HOLD: b <= IDLE;
      endcase
      if (b == DONE && go) b <= IDLE;
    end
  task leave(input [1:0] s); c <= s; endtask
  always @(posedge clk)
    if (rst) c <= IDLE;
    else case (c)
      IDLE: c <= RUN;
      RUN: if (stop) leave(IDLE); else leave(DONE);
      DONE: c <= IDLE;
      default: ;
    endcase
  always @(posedge clk)
    if (rst) begin d <= WAIT; n <= 0; end
    else case (d)
      WAIT: begin n <= STEP; d <= WORK; end
      WORK: if (stop) d <= WAIT; else begin n <= n + STEP; d <= OVER; end
      OVER: d <= WAIT;
      default: ;
    endcase
endmodule
"""
TB_FSM_FOUR = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles

@cocotb.test()
async def test_runs(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.go.value, dut.stop.value, dut.rst.value = 0, 0, 1
    await ClockCycles(dut.clk, 2)
    dut.rst.value = 0
    await ClockCycles(dut.clk, 12)
    dut.go.value = 1
    await ClockCycles(dut.clk, 12)
"""


@pytest.mark.slow
def test_a_jump_only_the_source_text_made_is_not_counted(tmp_path, capsys):
    _, out, status = _cover(tmp_path, capsys, RTL_FSM_FOUR, TB_FSM_FOUR)
    missed = {v["label"] for v in out["violations"]
              if v["kind"] == "fsm_arc_not_covered"}
    assert {
        "top.a::HOLD->IDLE",      # DONE's branch, shared with HOLD
        "top.b::DONE->HOLD",      # the write after the case wins
        "top.d::WORK->WAIT",      # unsized names: Verilator finds no fsm
    } <= missed, out
    assert not any("STEP" in x for x in missed), missed
    blind = {v["fsm"]: v["states"] for v in out["violations"]
             if v["kind"] == "fsm_arcs_not_seen"}
    # b's write after the case is for DONE alone
    assert blind == {"top.b": ["DONE"], "top.c": ["RUN"]}
    assert status == "fail"


# forms an ordinary design uses, each machine with every transition taken but
# one: a asks for RUN->IDLE only while the reset is on
RTL_FSM_FORMS = """\
module fsm__core (input wire clk, input wire rst, input wire go,
                  input wire stop, output reg [1:0] state);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
  reg [1:0] state__n;
  always @(posedge clk) if (rst) state <= IDLE; else state <= state__n;
  always @* begin
    state__n = state;
    case (state)
      IDLE: if (go) state__n = RUN;
      RUN: if (stop) state__n = IDLE; else if (go) state__n = DONE;
           else state__n = DONE;
      DONE: state__n = HOLD;
      HOLD: state__n = IDLE;
    endcase
  end
endmodule
module top (input wire clk, input wire rst, input wire go, input wire stop,
            input wire halt, output reg [1:0] a, output reg [1:0] b,
            output reg [1:0] c, output wire [1:0] d);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
  reg [1:0] a_n, c_n;
  always @(posedge clk) if (rst) a <= IDLE; else a <= a_n;
  always @* begin
    a_n = a;
    case (a)
      IDLE: if (go) a_n = RUN;
      RUN: if (halt) a_n = IDLE; else if (go) a_n = DONE; else a_n = DONE;
      DONE: a_n = HOLD;
      HOLD: a_n = IDLE;
    endcase
  end
  always @(posedge clk)
    if (rst) b <= IDLE;
    else case (b)
      IDLE: if (go) b <= RUN;
      RUN: begin b <= DONE; if (stop) b <= IDLE; end
      DONE: b <= HOLD;
      HOLD: b <= IDLE;
    endcase
  always @(posedge clk or posedge rst) if (rst) c <= IDLE; else c <= c_n;
  always @* begin
    c_n = 2'bxx;
    case (c)
      IDLE: c_n = go ? RUN : IDLE;
      RUN: case ({go, stop})
             2'd0: c_n = DONE;
             2'd1: c_n = IDLE;
             2'd2: c_n = DONE;
             2'd3: c_n = IDLE;
           endcase
      DONE: c_n = HOLD;
      HOLD: c_n = IDLE;
      default: c_n = 2'bxx;
    endcase
  end
  fsm__core u (.clk(clk), .rst(rst), .go(go), .stop(stop), .state(d));
endmodule
"""
TB_FSM_FORMS = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

@cocotb.test()
async def test_runs(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    for rst, go, stop, halt in [
            (1, 0, 0, 0), (0, 1, 0, 0), (0, 0, 1, 0), (0, 0, 0, 0),
            (0, 0, 0, 0), (0, 1, 0, 0), (0, 0, 0, 0), (0, 0, 0, 0),
            (0, 0, 0, 0), (0, 1, 0, 0), (1, 0, 0, 1), (0, 0, 0, 0)]:
        dut.rst.value, dut.go.value = rst, go
        dut.stop.value, dut.halt.value = stop, halt
        await FallingEdge(dut.clk)
"""


@pytest.mark.slow
def test_ordinary_forms_count_and_a_reset_does_not_pass_for_a_jump(
        tmp_path, capsys):
    _, out, status = _cover(tmp_path, capsys, RTL_FSM_FORMS, TB_FSM_FORMS)
    kinds = [(v["kind"], v.get("label")) for v in out["violations"]
             if v["kind"].startswith("fsm_a")]
    assert kinds == [("fsm_arc_not_covered", "top.a::RUN->IDLE")], out
    # 4 machines of 4 states, a reset and 5 jumps, and c's IDLE->IDLE
    assert (out["fsm_covered"], out["fsm_total"]) == (40, 41)
    assert status == "fail"


# in each, a flush or a reset lands on IDLE from DONE and the stop that would
# take DONE there is never raised: r's flush reads a bit of a vector, u1's is
# built into one variant only, f's comes before the case, so nothing tells it
# from the jump. s leaves RUN from outside the case. e is 400 branches deep.
_CHAIN = " else ".join(f"if (n == 9'd{i}) e <= DONE;" for i in range(400))
RTL_FSM_FLUSHED = """\
module kid #(parameter FL = 0) (input wire clk, input wire rst, input wire x,
             input wire go, input wire stop, output reg [1:0] s);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
  always @(posedge clk) if (rst || (FL != 0 && x)) s <= IDLE;
    else case (s)
      IDLE: if (go) s <= RUN;
      RUN, DONE: if (stop) s <= IDLE;
                 else if (go) s <= (s == RUN) ? DONE : HOLD;
      HOLD: s <= IDLE;
    endcase
endmodule
module top (input wire clk, input wire rst, input wire go, input wire stop,
            input wire x, output reg [1:0] r, output reg [1:0] f,
            output reg [1:0] s, output reg [1:0] e, output reg [8:0] n,
            output wire [3:0] k);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
  wire [1:0] ctl = {1'b0, x};
  always @(posedge clk) if (rst) r <= IDLE; else if (ctl[0]) r <= IDLE;
    else case (r)
      IDLE: if (go) r <= RUN;
      RUN, DONE: if (stop) r <= IDLE;
                 else if (go) r <= (r == RUN) ? DONE : HOLD;
      HOLD: r <= IDLE;
    endcase
  always @(posedge clk) if (rst) f <= IDLE;
    else begin
      if (x) f <= IDLE;
      case (f)
        IDLE: if (go) f <= RUN;
        RUN, DONE: if (stop) f <= IDLE;
                   else if (go) f <= (f == RUN) ? DONE : HOLD;
        HOLD: f <= IDLE;
      endcase
    end
  always @(posedge clk) if (rst) s <= IDLE;
    else begin
      case (s)
        IDLE: if (go) s <= RUN;
        RUN: if (go) s <= DONE;
        DONE: s <= HOLD;
        HOLD: s <= IDLE;
      endcase
      if (s == RUN && stop) s <= IDLE;
    end
  always @(posedge clk) if (rst) n <= 0; else n <= n + 9'd1;
  always @(posedge clk) if (rst) e <= IDLE;
    else case (e)
      IDLE: e <= RUN;
      RUN: CHAIN
      DONE: if (stop) e <= HOLD; else e <= IDLE;
      HOLD: e <= IDLE;
    endcase
  kid #(.FL(0)) u0 (.clk(clk), .rst(rst), .x(x), .go(go), .stop(stop),
                    .s(k[1:0]));
  kid #(.FL(1)) u1 (.clk(clk), .rst(rst), .x(x), .go(go), .stop(stop),
                    .s(k[3:2]));
endmodule
""".replace("CHAIN", _CHAIN)
TB_FSM_FLUSHED = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

@cocotb.test()
async def test_runs(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    for rst, go, stop, x in [
            (1, 0, 0, 0), (0, 1, 0, 0), (0, 0, 1, 0), (0, 1, 0, 0),
            (0, 1, 0, 0), (0, 1, 0, 0), (0, 0, 0, 0), (0, 1, 0, 0),
            (0, 1, 0, 0), (0, 0, 0, 1), (1, 0, 0, 0), (0, 0, 0, 0)]:
        dut.rst.value, dut.go.value = rst, go
        dut.stop.value, dut.x.value = stop, x
        await FallingEdge(dut.clk)
"""


@pytest.mark.slow
def test_a_flush_does_not_pass_for_a_jump_never_taken(tmp_path, capsys):
    _, out, status = _cover(tmp_path, capsys, RTL_FSM_FLUSHED,
                            TB_FSM_FLUSHED)
    missed = {v["label"] for v in out["violations"]
              if v["kind"] == "fsm_arc_not_covered"}
    assert {f"top.{m}::DONE->IDLE" for m in ("r", "u0.s", "u1.s")} \
        | {"top.e::DONE->HOLD", "top.e::HOLD->IDLE"} == missed, out
    blind = {v["fsm"]: v["states"] for v in out["violations"]
             if v["kind"] == "fsm_arcs_not_seen"}
    assert blind == {"top.f": ["DONE", "RUN"], "top.s": ["RUN"]}
    assert status == "fail"


# u0 and u1 step on a divider of their own; h holds in RUN from outside the
# case, which is no jump. a, b, c and d leave a state from outside the case.
_FOUR = """\
      case (S)
        IDLE: if (go) S <= RUN;
        RUN: if (go) S <= DONE;
        DONE: S <= HOLD;
        HOLD: S <= IDLE;
      endcase"""
_STEP = """\
  always @(posedge clk) if (rst) S <= IDLE;
    else begin
      BEFORE
CASE
      AFTER
    end
"""


def _step(name, before="", after=""):
    return _STEP.replace("CASE", _FOUR).replace("BEFORE", before) \
        .replace("AFTER", after).replace("S <=", f"{name} <=") \
        .replace("(S)", f"({name})")


RTL_FSM_OUTSIDE = """\
module kid #(parameter DIV = 2) (input wire clk, input wire rst,
             input wire go, input wire stop, output reg [1:0] s);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
  reg [3:0] cnt;
  always @(posedge clk) if (rst) begin s <= IDLE; cnt <= 0; end
    else if (cnt == DIV - 1) begin
      cnt <= 0;
      case (s)
        IDLE: if (go) s <= RUN;
        RUN: if (stop) s <= IDLE; else if (go) s <= DONE;
        DONE: s <= HOLD;
        HOLD: s <= IDLE;
      endcase
    end else cnt <= cnt + 4'd1;
endmodule
module top (input wire clk, input wire rst, input wire go, input wire stop,
            input wire x, output reg [1:0] h, output reg [1:0] a,
            output reg [1:0] b, output reg [1:0] c, output reg [1:0] d,
            output reg [1:0] e, output wire [3:0] k);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
""" + _step("h", after="if (h == RUN && x) h <= h;") \
    + _step("a", after="case (1'b1) a == RUN && x: a <= IDLE; "
                       "default: ; endcase") \
    + _step("b", after="if (x) b <= (b == RUN) ? IDLE : b;") \
    + _step("c", before="c <= (c == RUN && x) ? IDLE : c;") \
    + _step("d", after="if (d != IDLE && d[1] && x) d <= IDLE;") \
    + _step("e", after="case ({e, x}) {RUN, 1'b1}: e <= IDLE; "
                       "default: ; endcase") + """\
  kid #(.DIV(2)) u0 (.clk(clk), .rst(rst), .go(go), .stop(stop), .s(k[1:0]));
  kid #(.DIV(3)) u1 (.clk(clk), .rst(rst), .go(go), .stop(stop), .s(k[3:2]));
endmodule
"""
TB_FSM_OUTSIDE = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

@cocotb.test()
async def test_runs(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    for rst, go, stop, clocks in [(1, 0, 0, 2), (0, 1, 0, 30), (0, 1, 1, 30)]:
        dut.rst.value, dut.go.value = rst, go
        dut.stop.value, dut.x.value = stop, 0
        for _ in range(clocks):
            await FallingEdge(dut.clk)
"""


@pytest.mark.slow
def test_a_write_outside_the_case_is_named_and_a_divider_or_hold_is_not(
        tmp_path, capsys):
    _, out, status = _cover(tmp_path, capsys, RTL_FSM_OUTSIDE, TB_FSM_OUTSIDE)
    blind = {v["fsm"]: v["states"] for v in out["violations"]
             if v["kind"] == "fsm_arcs_not_seen"}
    # which states a, d and e mean is not known: all but the target are named
    assert blind == {"top.a": ["DONE", "HOLD", "RUN"], "top.b": ["RUN"],
                     "top.c": ["RUN"], "top.d": ["DONE", "HOLD", "RUN"],
                     "top.e": ["DONE", "HOLD", "RUN"]}, out
    assert not [v for v in out["violations"]
                if v["kind"] == "fsm_arc_not_covered"], out
    # Verilator knows h, a, b, d and e: 4 states, a reset and 2 jumps each, and
    # 2 more jumps are counted here. Of c it knows nothing, nor of kid: 4 jumps
    # and 5 in each copy. A named state keeps the jumps that could be counted.
    assert out["fsm_covered"] == out["fsm_total"] == 5 * 9 + 4 + 2 * 5
    assert status == "fail"


RTL_FSM_WIDTHS = """\
module kid #(parameter DIV = 2) (input wire clk, input wire rst,
             input wire go, input wire stop, input wire x,
             output reg [1:0] s);
  localparam IDLE = 0, RUN = 1, DONE = 2, HOLD = 3;
  localparam CW = $clog2(DIV);
  reg [CW-1:0] cnt;
  always @(posedge clk) if (rst) begin s <= IDLE; cnt <= 0; end
    else if (cnt == CW'(DIV - 1)) begin
      cnt <= 0;
      case (s)
        IDLE: if (go) s <= RUN;
        RUN: if (stop) s <= IDLE; else if (go) s <= DONE;
        DONE: s <= HOLD;
        HOLD: s <= IDLE;
      endcase
      if (x) s <= (s == IDLE) ? s : IDLE;
    end else cnt <= cnt + 1'b1;
endmodule
module mode #(parameter MODE = "FAST", parameter DIV = 2) (input wire clk,
              input wire rst, input wire go, input wire stop,
              output reg [1:0] s);
  localparam IDLE = 2'd0, RUN = 2'd1, DONE = 2'd2, HOLD = 2'd3;
  reg [3:0] cnt;
  reg [1:0] n;
  always @(posedge clk) if (rst || cnt == 4'(DIV - 1)) cnt <= 0;
    else cnt <= cnt + 4'd1;
  always @(posedge clk) if (rst) s <= IDLE;
    else if (MODE == "FAST" || cnt == 4'(DIV - 1)) s <= n;
  always @* begin
    n = s;
    case (s)
      IDLE: if (go) n = RUN;
      RUN: if (stop) n = IDLE; else if (go) n = DONE;
      DONE: n = HOLD;
      HOLD: n = IDLE;
    endcase
  end
endmodule
module top (input wire clk, input wire rst, input wire go, input wire stop,
            input wire x, output wire [7:0] k);
  kid #(.DIV(2)) u0 (.clk(clk), .rst(rst), .go(go), .stop(stop), .x(x),
                     .s(k[1:0]));
  kid #(.DIV(5)) u1 (.clk(clk), .rst(rst), .go(go), .stop(stop), .x(x),
                     .s(k[3:2]));
  mode #(.MODE("FAST")) u2 (.clk(clk), .rst(rst), .go(go), .stop(stop),
                            .s(k[5:4]));
  mode #(.MODE("SLOWER"), .DIV(4'd5)) u3 (.clk(clk), .rst(rst), .go(go),
                                          .stop(stop), .s(k[7:6]));
endmodule
"""


@pytest.mark.slow
def test_copies_whose_widths_differ_are_counted(tmp_path, capsys):
    _, out, status = _cover(tmp_path, capsys, RTL_FSM_WIDTHS, TB_FSM_OUTSIDE)
    assert not [v for v in out["violations"]
                if v["kind"].startswith("fsm_")], out
    assert out["fsm_covered"] == out["fsm_total"] == 25


@pytest.mark.slow
def test_same_fsm_as_one_choice_per_state_passes(tmp_path, capsys):
    ws = make_ws(tmp_path, RTL_FSM_CASE)
    (ws / "tb" / "test_top.py").write_text(TB_FSM_ALL_ARCS, encoding="utf-8")
    code = check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["fsm_pct"] == 100.0 and out["fsm_total"] == 11


@pytest.mark.slow
def test_expr_term_never_deciding_fails_naming_it(tmp_path, capsys):
    ws = make_ws(tmp_path, RTL_EXPR_TERM)
    (ws / "tb" / "test_top.py").write_text(TB_EXPR, encoding="utf-8")
    (ws / "spec" / "spec.yaml").write_text(
        "top: top\nrequirements: []\ncover: {expr_min: 100}\n",
        encoding="utf-8")
    code = check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert out["line_pct"] == 100.0 and out["toggle_pct"] == 100.0
    errors, infos = _errors_and_infos(out)
    assert set(errors) == {"expr_coverage_below_threshold"}, errors
    assert [v["label"] for v in infos if v["kind"] == "expr_not_covered"] \
        == ["(b==0) => 0"]
    assert out["fsm_total"] == 0 and out["fsm_pct"] is None


def _dat_line(count, **keys):
    body = "".join(f"\x01{k}\x02{v}" for k, v in keys.items())
    return f"C '{body}' {count}\n"


def test_parse_dat_reads_fsm_and_expr_points_only(tmp_path):
    dat = tmp_path / "coverage.dat"
    dat.write_text(
        "# SystemC::Coverage-3\n"
        + _dat_line(4, f="rtl/top.v", l=6, t="fsm_arc", o="top.s::ANY->A[reset]",
                    Fv="top.s", Ff="ANY", Ft="A", Fg="reset")
        + _dat_line(0, f="rtl/top.v", l=6, t="fsm_arc", o="top.s::A->B",
                    Fv="top.s", Ff="A", Ft="B")
        + _dat_line(2, f="rtl/top.v", l=6, t="fsm_state", o="top.s::A",
                    Fv="top.s", Ft="A")
        + _dat_line(3, f="rtl/top.v", l=9, t="expr", o="(a==1 && b==1) => 1")
        + _dat_line(7, f="rtl/top.v", l=9, t="branch", o="if")
        + _dat_line(7, f="rtl/top.v", l=9, t="toggle", o="a:0->1"),
        encoding="utf-8")
    pts = check_cover.parse_dat(dat)
    assert [(p["kind"], p["label"], p["count"]) for p in pts] == [
        ("fsm_arc", "top.s::ANY->A[reset]", 4), ("fsm_arc", "top.s::A->B", 0),
        ("fsm_state", "top.s::A", 2), ("expr", "(a==1 && b==1) => 1", 3)]
    assert pts[0]["reset"] and not pts[1]["reset"]
    assert (pts[1]["var"], pts[1]["from"], pts[1]["to"]) == ("top.s", "A", "B")


def _pt(kind, label, count, line=6, **fsm):
    return {"kind": kind, "file": "/ws/rtl/top.v", "line": line,
            "label": label, "count": count, "var": fsm.get("var"),
            "from": fsm.get("frm"), "to": fsm.get("to"),
            "reset": fsm.get("reset", False)}


NO_EXCLUDES = {"line": {}, "toggle": {}}


def test_count_fsm_expr_thresholds_and_exclusions():
    pts = [_pt("fsm_state", "top.s::A", 3, var="top.s", to="A"),
           _pt("fsm_state", "top.s::B", 1, var="top.s", to="B"),
           _pt("fsm_arc", "top.s::ANY->A[reset]", 1, var="top.s", frm="ANY",
               to="A", reset=True),
           _pt("fsm_arc", "top.s::A->B", 1, var="top.s", frm="A", to="B"),
           _pt("fsm_arc", "top.s::B->A", 0, var="top.s", frm="B", to="A"),
           _pt("expr", "(a==0) => 0", 5, line=9),
           _pt("expr", "(b==0) => 0", 0, line=9),
           _pt("fsm_state", "top.x::Q", 0, var="top.x", to="Q") | {
               "file": "/ws/tb/helper.v"}]  # not the DUT's rtl: ignored
    v, c = check_cover.count_fsm_expr(pts, {"top.v"}, NO_EXCLUDES, 100.0, 90.0)
    assert (c["fsm_covered"], c["fsm_total"]) == (4, 5)
    assert (c["expr_covered"], c["expr_total"]) == (1, 2)
    kinds = sorted(x["kind"] for x in v)
    assert kinds == ["expr_coverage_below_threshold", "expr_not_covered",
                     "fsm_arc_not_covered", "fsm_coverage_below_threshold"]
    fsm_err = next(x for x in v if x["kind"] == "fsm_coverage_below_threshold")
    assert fsm_err["missed"] == ["top.v:6 top.s::B->A"]

    ex = {"line": {}, "toggle": {("top.v", 6, "top.s::B->A"): "why",
                                 ("top.v", 9, "(b==0) => 0"): "why"}}
    v, c = check_cover.count_fsm_expr(pts, {"top.v"}, ex, 100.0, 90.0)
    assert v == [] and c["fsm_pct"] == 100.0 and c["expr_pct"] == 100.0


def test_count_fsm_expr_with_none_has_no_threshold():
    v, c = check_cover.count_fsm_expr([], {"top.v"}, NO_EXCLUDES, 100.0, 90.0)
    assert v == []
    assert c == {"fsm_pct": None, "fsm_covered": 0, "fsm_total": 0,
                 "expr_pct": None, "expr_covered": 0, "expr_total": 0}


def test_state_with_no_extracted_transition_is_named():
    # Verilator saw states A and B but no arc out of B (an else-if chain):
    # a count it never made must not read as coverage
    pts = [_pt("fsm_state", "top.s::A", 1, var="top.s", to="A"),
           _pt("fsm_state", "top.s::B", 1, var="top.s", to="B", line=8),
           _pt("fsm_arc", "top.s::ANY->A[reset]", 1, var="top.s", frm="ANY",
               to="A", reset=True),
           _pt("fsm_arc", "top.s::A->B", 1, var="top.s", frm="A", to="B")]
    v, _ = check_cover.count_fsm_expr(pts, {"top.v"}, NO_EXCLUDES, 100.0, 90.0)
    assert [(x["kind"], x["severity"], x["states"]) for x in v] == [
        ("fsm_arcs_not_seen", "error", ["B"])]


def test_only_an_uncountable_state_is_blind_once_the_tree_is_read():
    pts = _blind_fsm(4)
    every = {("top.s", x) for x in "ABCD"}
    v, _ = check_cover.count_fsm_expr(pts, {"top.v"}, NO_EXCLUDES, 100.0,
                                      90.0, every, {})
    assert v == []
    v, _ = check_cover.count_fsm_expr(pts, {"top.v"}, NO_EXCLUDES, 100.0,
                                      90.0, every,
                                      {("top.s", "C"): ("top.v", 3)})
    assert [(x["kind"], x["severity"], x["states"]) for x in v] == [
        ("fsm_arcs_not_seen", "error", ["C"])]


def test_parse_branches_sums_line_and_branch_points_per_module(tmp_path):
    dat = tmp_path / "coverage.dat"
    dat.write_text(
        "# SystemC::Coverage-3\n"
        + _dat_line(3, f="rtl/top.v", l=7, n=9, page="v_branch/kid", o="if")
        + _dat_line(2, f="rtl/top.v", l=7, n=9, page="v_branch/kid", o="if")
        + _dat_line(4, f="rtl/top.v", l=8, n=9, page="v_line/kid__W2")
        + _dat_line(5, f="rtl/top.v", l=9, n=9, page="v_toggle/kid"),
        encoding="utf-8")
    assert check_cover.parse_branches(dat) == {
        ("kid", "top.v", 7, 9): 5, ("kid__W2", "top.v", 8, 9): 4}


def test_a_jump_is_counted_on_its_own_side_and_no_more_than_was_seen():
    import fsmlib
    n = {("m", "t.v", 7, 9): 6, ("m", "t.v", 7, 10): 2,  # an if and its else
         ("m", "t.v", 8, 5): 1}                          # an if alone
    taken, other = ("t.v", 7, 9, 0), ("t.v", 7, 9, 1)
    lone = ("t.v", 8, 5, 0)
    own = {"after": False, "shared": set(), "loose": set()}

    def count(ways, watched=99, **f):
        return fsmlib._taken({**own, **f}, 0, ways, n, "m", watched)
    assert count([({}, taken, False)]) == 6
    assert count([({}, other, False)]) == 2
    assert count([({}, taken, False), ({}, lone, False)]) == 7
    # the branch ran, but the register never made the jump, or made it less
    assert count([({}, taken, False)], 0) == 0
    assert count([({}, taken, True)], 4) == 4
    # no counter, or one the run did not write: what the register did
    assert count([({}, None, False)], 3) == 3
    assert count([({}, ("t.v", 99, 1, 0), False)], 3) == 3
    # unless a write outside the case may go to the same state
    assert count([({}, None, False)], 3, loose={None}) is None
    assert count([({}, taken, False)], 4, loose={None}) == 4
    assert count([({}, taken, False)], 4, loose={None}, shared={0}) is None


def test_a_condition_that_cannot_be_written_down_is_none():
    import fsmlib
    ref = {"type": "VARREF", "name": "ck"}
    mod = fsmlib._Module.__new__(fsmlib._Module)
    mod.vars = {"ck": {}}
    assert mod._render({"type": "NOT", "lhsp": [ref]}, set()) == "(~ck)"
    assert mod._render({"type": "NOT", "lhsp": [ref]}, {"ck"}) is None
    # a bit select, and a node with no operand at all
    assert mod._render({"type": "SEL", "fromp": [ref]}, set()) is None
    assert mod._render({}, set()) is None


def test_each_parameterised_copy_keeps_its_own_condition():
    import fsmlib
    two, three = {"ran": "cnt == 1", "live": "1"}, {"ran": "cnt == 2",
                                                    "live": "1"}
    assert fsmlib._per_copy([({"W": "2"}, two), ({"W": "3"}, two)]) == two
    got = fsmlib._per_copy([({"DIV": "2"}, two), ({"DIV": "3"}, three)])
    assert got["ran"].count("DIV == ") == 2 and "||" in got["ran"]
    # two copies the parameters do not tell apart: not known
    assert fsmlib._per_copy([({"W": "2"}, two), ({"W": "2"}, three)]) == {}
    assert fsmlib._per_copy([({}, two), ({}, three)]) == {}


def test_a_condition_reads_the_register_in_a_way_that_is_known_or_not():
    import fsmlib
    s = {"type": "VARREF", "name": "s"}
    idle = {"type": "NEQ", "lhsp": [s],
            "rhsp": [{"type": "CONST", "name": "2'h0"}]}
    bit = {"type": "SEL", "fromp": [s]}
    assert not fsmlib._unread(idle, "s")
    # false in state 0 by itself, and still unknown in the others
    assert fsmlib._unread({"type": "LOGAND", "lhsp": [idle], "rhsp": [bit]},
                          "s")


def test_an_unwatched_jump_counts_only_from_a_branch_of_its_own():
    import fsmlib
    n, key = {("m", "t.v", 7, 9): 6}, ("t.v", 7, 9, 0)
    own = {"after": False, "shared": set(), "loose": set()}

    def count(f, *way):
        return fsmlib._taken(f, 0, [({}, *way)], n, "m", None)
    assert count(own, key, False) == 6
    # unknown, never zero: a shared case item, a write after the case, a
    # replaced assignment, no counter
    assert count({**own, "shared": {0}}, key, False) is None
    assert count({**own, "after": True}, key, False) is None
    assert count(own, key, True) is None
    assert count(own, None, False) is None


def _blind_fsm(n_blind):
    # 4 states, all entered; only the first 4 - n_blind have an arc out
    names = ["A", "B", "C", "D"]
    pts = [_pt("fsm_state", f"top.s::{x}", 1, var="top.s", to=x, line=6)
           for x in names]
    pts.append(_pt("fsm_arc", "top.s::ANY->A[reset]", 1, var="top.s",
                   frm="ANY", to="A", reset=True))
    for i, x in enumerate(names[:4 - n_blind]):
        nxt = names[(i + 1) % 4]
        pts.append(_pt("fsm_arc", f"top.s::{x}->{nxt}", 1, var="top.s",
                       frm=x, to=nxt))
    return pts


def test_blind_fsm_fails_and_excludes_by_state():
    # states whose transitions nothing accounts for add nothing to the fsm
    # tally, so the finding itself has to fail the gate
    v, c = check_cover.count_fsm_expr(_blind_fsm(4), {"top.v"}, NO_EXCLUDES,
                                      100.0, 90.0)
    assert [(x["kind"], x["severity"], x["states"]) for x in v] == [
        ("fsm_arcs_not_seen", "error", ["A", "B", "C", "D"])]
    assert c["fsm_pct"] == 100.0

    # a reasoned exclusion (line of the state, label the bare state) takes
    # a state out of the finding
    ex = {"line": {}, "toggle": {("top.v", 6, "C"): "why",
                                 ("top.v", 6, "D"): "why"}}
    v, c = check_cover.count_fsm_expr(_blind_fsm(3), {"top.v"}, ex,
                                      100.0, 90.0)
    assert [(x["kind"], x["severity"], x["states"]) for x in v] == [
        ("fsm_arcs_not_seen", "error", ["B"])]
    assert c["fsm_pct"] == 100.0

    # every blind state excluded: nothing to say
    ex["toggle"][("top.v", 6, "B")] = "why"
    v, _ = check_cover.count_fsm_expr(_blind_fsm(3), {"top.v"}, ex,
                                      100.0, 90.0)
    assert v == []


def test_new_cover_kinds_route_to_testbench_with_a_remediation():
    import cluster_violations
    rem = REPO / "skills" / "vde" / "reference" / "remediations"
    for kind in ("fsm_coverage_below_threshold", "expr_coverage_below_threshold",
                 "fsm_arc_not_covered", "fsm_state_not_covered",
                 "expr_not_covered"):
        assert cluster_violations.FIXER_HINTS[kind] == "testbench", kind
        assert (rem / f"{kind}.md").is_file(), kind
    # a transition nothing can count is fixed in the rtl, not the tests
    for kind in ("fsm_arcs_not_seen", "fsm_not_followed",
                 "coverage_off_comment"):
        assert cluster_violations.FIXER_HINTS[kind] == "rtl", kind
        assert (rem / f"{kind}.md").is_file(), kind

    for kind in ("requirement_cover_not_hit", "requirement_cover_label_missing",
                 "cover_point_not_hit"):
        assert cluster_violations.FIXER_HINTS[kind] == "testbench", kind
        assert (rem / f"{kind}.md").is_file(), kind


# #80b: SV cover points tied to requirements
def test_parse_dat_reads_a_user_cover_point(tmp_path):
    dat = tmp_path / "coverage.dat"
    dat.write_text(
        "# SystemC::Coverage-3\n"
        + _dat_line(3, f="cover/top_cover.sv", l=7, t="user", o="WRAP",
                    h="TOP.top.u_cover.WRAP"),
        encoding="utf-8")
    [p] = check_cover.parse_dat(dat)
    assert (p["kind"], p["label"], p["count"], p["line"], p["hier"]) == (
        "user", "WRAP", 3, 7, "TOP.top.u_cover.WRAP")


def _upt(label, count, hier=None, file="/ws/cover/top_cover.sv", line=7):
    return {"kind": "user", "file": file, "line": line, "label": label,
            "count": count, "var": None, "from": None, "to": None,
            "reset": False, "hier": hier or f"TOP.top.u_cover.{label}"}


NAMES = {"top.v", "top_cover.sv"}


def test_requirement_cover_hit_passes_and_is_counted():
    reqs = [{"id": "REQ-WRAP", "text": "wraps", "check": "sim",
             "cover": ["WRAP"]}]
    v, c = check_cover.count_requirement_covers(
        [_upt("WRAP", 2)], NAMES, reqs)
    assert v == []
    assert c["requirement_covers"] == {"REQ-WRAP": {"WRAP": 2}}
    assert (c["user_pct"], c["user_covered"], c["user_total"]) == (100.0, 1, 1)


def test_requirement_cover_never_hit_fails_naming_requirement_and_label():
    reqs = [{"id": "REQ-HOLD", "text": "holds", "check": "sim",
             "cover": ["HOLD"]}]
    v, c = check_cover.count_requirement_covers(
        [_upt("HOLD", 0)], NAMES, reqs)
    [x] = v
    assert (x["kind"], x["severity"], x["refs"], x["label"]) == (
        "requirement_cover_not_hit", "error", ["REQ-HOLD"], "HOLD")
    assert "REQ-HOLD" in x["msg"] and "HOLD" in x["msg"]
    assert c["user_pct"] == 0.0


def test_every_instance_of_a_requirement_cover_must_be_hit():
    reqs = [{"id": "REQ-W", "text": "t", "check": "sim", "cover": ["WRAP"]}]
    pts = [_upt("WRAP", 1, hier="TOP.top.a.WRAP"),
           _upt("WRAP", 0, hier="TOP.top.b.WRAP")]
    v, c = check_cover.count_requirement_covers(pts, NAMES, reqs)
    assert [(x["kind"], x["hier"]) for x in v] == [
        ("requirement_cover_not_hit", "TOP.top.b.WRAP")]
    assert c["requirement_covers"] == {"REQ-W": {"WRAP": 1}}


def test_requirement_cover_label_with_no_statement_fails():
    # a label that names nothing must never pass for free
    reqs = [{"id": "REQ-X", "text": "t", "check": "sim", "cover": ["NOPE"]}]
    v, c = check_cover.count_requirement_covers([_upt("WRAP", 1)], NAMES, reqs)
    assert [(x["kind"], x["refs"], x["label"]) for x in v] == [
        ("requirement_cover_label_missing", ["REQ-X"], "NOPE")]
    assert c["requirement_covers"] == {"REQ-X": {"NOPE": 0}}


def test_unnamed_cover_point_not_hit_is_info_only():
    v, c = check_cover.count_requirement_covers(
        [_upt("SPARE", 0), _upt("OTHER", 0, file="/ws/tb/helper.sv")],
        NAMES, [{"id": "REQ-A", "text": "t", "check": "sim"}])
    # helper.sv is not the DUT's rtl/ or cover/: ignored entirely
    assert [(x["kind"], x["severity"]) for x in v] == [
        ("cover_point_not_hit", "info")]
    assert (c["user_total"], c["requirement_covers"]) == (1, {})


COVER_BIND = """\
module top_cover (input wire clk, input wire rst, input wire [3:0] count);
  WRAP: cover property (@(posedge clk) disable iff (rst)
                        count == 4'd15 ##1 count == 4'd0);
  NEVER: cover property (@(posedge clk) disable iff (rst)
                         count == 4'd3 ##1 count == 4'd3);
endmodule
bind top top_cover u_cover (.clk(clk), .rst(rst), .count(count));
"""


@pytest.mark.slow
def test_bound_cover_point_never_hit_fails_the_gate(tmp_path, capsys):
    ws = make_ws(tmp_path, RTL)
    (ws / "cover").mkdir()
    (ws / "cover" / "top_cover.sv").write_text(COVER_BIND, encoding="utf-8")
    (ws / "spec" / "spec.yaml").write_text(
        "top: top\nrequirements:\n"
        "  - {id: REQ-WRAP, text: wraps, check: sim, cover: [WRAP]}\n"
        "  - {id: REQ-STUCK, text: holds, check: sim, cover: [NEVER]}\n",
        encoding="utf-8")
    code = check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    errs = [(v["kind"], v["refs"], v.get("label")) for v in out["violations"]
            if v["severity"] == "error"]
    assert errs == [("requirement_cover_not_hit", ["REQ-STUCK"], "NEVER")]
    assert out["requirement_covers"] == {"REQ-WRAP": {"WRAP": 1},
                                         "REQ-STUCK": {"NEVER": 0}}
    # the bind file is a cover input, never part of the DUT's line count
    assert out["line_pct"] == 100.0
    gate_result = gate.evaluate("cover", _cover_gate_row(), out)
    assert gate_result["status"] == "fail"


# #80c: the load branch is reached only by the holdout test
RTL_LOAD = """\
module top (input wire clk, input wire rst, input wire ld,
            output reg [3:0] count);
  always @(posedge clk) begin
    if (rst)
      count <= 4'd0;
    else if (ld)
      count <= 4'hA;
    else
      count <= count + 4'd1;
  end
endmodule
"""

HOLDOUT_LOAD = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

@cocotb.test()
async def test_secret_load_path(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.ld.value = 0
    await FallingEdge(dut.clk)
    dut.rst.value = 1
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    dut.ld.value = 1
    await FallingEdge(dut.clk)
    dut.ld.value = 0
    assert int(dut.count.value) == 0xA
"""


@pytest.mark.slow
def test_point_hit_only_by_holdout_is_covered_in_merged_only(tmp_path,
                                                             capsys):
    ws = make_ws(tmp_path, RTL_LOAD)
    (ws / "tb" / "test_top.py").write_text(
        TB.replace("    dut.rst.value = 1",
                   "    dut.ld.value = 0\n    dut.rst.value = 1"),
        encoding="utf-8")
    (ws / "holdout").mkdir()
    (ws / "holdout" / "test_hold.py").write_text(HOLDOUT_LOAD,
                                                  encoding="utf-8")
    code = check_cover.main(["--workspace", str(ws)])
    raw = capsys.readouterr().out
    out = json.loads(raw)
    # tb-only: the load line is uncovered, and the verdict is tb-only
    assert code == 1, out
    missed = [v for v in out["violations"] if v["kind"] == "line_not_covered"]
    assert [v["line"] for v in missed] == [7]
    assert out["line_pct"] < 100.0
    # merged: the holdout test reached it
    m = out["merged"]
    assert m["line_pct"] == 100.0
    assert m["line_covered"] == m["line_total"] == out["line_total"]
    # the merged count is verilator_coverage's own on the merged .dat
    info = tmp_path / "independent.info"
    proc = check_cover.checklib.run_tool(
        [str(check_cover.EDA_BIN), "verilator_coverage", "--write-info",
         str(info), str(ws / check_cover.MERGED_DAT_NAME)],
        capture_output=True, text=True, wall=600)
    assert proc.returncode == 0, proc.stderr
    _, c = check_cover.count_coverage(
        check_cover.parse_info(info), {"top.v"},
        {"line": {}, "toggle": {}}, 0.0, 0.0)
    assert (c["line_covered"], c["line_total"]) == (m["line_covered"],
                                                    m["line_total"])
    assert (c["toggle_covered"], c["toggle_total"]) == (
        m["toggle_covered"], m["toggle_total"])
    # nothing of the holdout bench reaches the report or stays in holdout/
    assert "secret" not in raw and "test_hold" not in raw
    assert not (ws / "holdout" / "coverage.dat").exists()


RTL_SYNTAX_ERROR = """\
module top (input wire clk, input wire rst, output reg [3:0] count);
  always @(posedge clk) count <= rst ? 4'd0 : count + 4'd1
  // missing semicolon above - a real verilator build error, not just a
  // lint warning.
endmodule
"""


@pytest.mark.slow
def test_failed_verilator_build_refuses_cover(tmp_path, capsys):
    # a build that never produces a coverage binary at all (a genuine
    # compile error, gates.yaml-adjacent to the launcher-crash cases
    # elsewhere in this file) must refuse the gate, never silently report
    # zero/partial coverage.
    ws = make_ws(tmp_path, RTL_SYNTAX_ERROR)
    code = check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert out["status"] == "error"
    assert "coverage run failed" in out["remediation"]
    assert not (ws / "tb" / "coverage.dat").exists()


def test_crashed_coverage_info_launcher_is_an_error(tmp_path, monkeypatch):
    # a failed launcher (nonzero exit, no output) fails the gate - unit-
    # level (no real cocotb+verilator build needed): write_coverage_info()
    # is the one piece of run_coverage() that shells out through bin/eda.
    from checklib import CheckError
    import pytest
    bad_eda = tmp_path / "bad-eda.sh"
    bad_eda.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
    bad_eda.chmod(0o755)
    monkeypatch.setattr(check_cover, "EDA_BIN", bad_eda)
    fake_dat = tmp_path / "coverage.dat"
    fake_dat.write_text("# SystemC::Coverage-3\n", encoding="utf-8")
    with pytest.raises(CheckError, match="127"):
        check_cover.write_coverage_info(tmp_path, fake_dat)


def test_no_tb_modules_is_an_error(tmp_path, capsys):
    ws = make_ws(tmp_path, RTL)
    (ws / "tb" / "test_top.py").unlink()
    code = check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2
    assert "no test_*.py modules" in out["remediation"]


def test_bad_exclusion_entry_is_an_error(tmp_path, capsys):
    ws = make_ws(tmp_path, RTL)
    (ws / "rtl" / "cover_exclude.yaml").write_text(
        "- file: top.v\n  line: 6\n", encoding="utf-8")  # no reason
    code = check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2
    assert "reason" in out["remediation"]


def test_parse_info_distinguishes_toggle_from_branch_labels(tmp_path):
    info = tmp_path / "c.info"
    info.write_text(
        "SF:top.v\n"
        "DA:6,3\n"
        "BRDA:6,0,clk:0->1,3\n"
        "BRDA:7,0,if,1\n"
        "BRDA:7,0,else,0\n"
        "end_of_record\n", encoding="utf-8")
    parsed = check_cover.parse_info(info)
    data = parsed["top.v"]
    assert data["line"] == {6: 3}
    assert data["toggle"] == {(6, "clk:0->1"): 3}  # the "if"/"else" branch
    # labels never match TOGGLE_LABEL_RE and are correctly left out.


def test_parse_info_empty_report_is_an_error(tmp_path):
    from checklib import CheckError
    import pytest
    info = tmp_path / "empty.info"
    info.write_text("", encoding="utf-8")
    with pytest.raises(CheckError):
        check_cover.parse_info(info)


@pytest.mark.slow
def test_relative_workspace_reaches_full_coverage(tmp_path, capsys,
                                                   monkeypatch):
    """M5 regression (found running the real /vde skill end to end on
    counter8): write_coverage_info's own `cwd=str(ws)` combined with an
    unresolved-relative `info_path`/`coverage_dat` (both built from that
    same, possibly-relative, ws) doubled the workspace's own relative
    prefix under verilator_coverage's cwd and it could never find its own
    input. A relative --workspace must still reach full coverage."""
    ws = make_ws(tmp_path, RTL)
    monkeypatch.chdir(tmp_path)
    code = check_cover.main(["--workspace", "ws"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["status"] == "pass"
    assert out["line_pct"] == 100.0


# simdiff (#86): a blocking write `a` read by a block on a buffered copy of
# the clock. Icarus runs the copy-clocked block a delta later, so b sees the
# new a; Verilator runs it in source order, so b sees the old one.
RTL_RACE = """\
module top (input wire clk, input wire rst, output reg [3:0] count,
            output reg [3:0] prev);
  wire clk_b = clk;
  always @(posedge clk_b) if (rst) prev = 4'd0; else prev = count;
  always @(posedge clk) if (rst) count = 4'd0; else count = count + 4'd1;
endmodule
"""

TB_RACE = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

@cocotb.test()
async def test_prev_lags_count(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.rst.value = 1
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    for _ in range(20):
        await FallingEdge(dut.clk)
        assert int(dut.prev.value) == (int(dut.count.value) - 1) % 16
"""


def _res(passed, skipped=False, wall=0.5):
    return {"passed": passed, "skipped": skipped, "wall_s": wall}


def test_simdiff_agreeing_runs_have_no_findings():
    vs, table = check_cover.simdiff({
        "icarus": {"t_a": _res(True), "t_b": _res(False)},
        "verilator": {"t_a": _res(True, wall=0.2), "t_b": _res(False)}})
    assert vs == []
    assert table["t_a"] == {"icarus": {"result": "pass", "wall_s": 0.5},
                            "verilator": {"result": "pass", "wall_s": 0.2}}
    assert table["t_b"]["icarus"]["result"] == "fail"


def test_simdiff_names_each_test_that_differs():
    vs, _ = check_cover.simdiff({
        "icarus": {"t_a": _res(True), "t_b": _res(False), "t_c": _res(True)},
        "verilator": {"t_a": _res(True), "t_b": _res(True)}})
    assert [(v["kind"], v["module"], v["severity"]) for v in vs] == [
        ("sim_mismatch", "t_b", "error"), ("sim_mismatch", "t_c", "error")]
    assert vs[0]["results"] == {"icarus": "fail", "verilator": "pass"}
    assert vs[1]["results"] == {"icarus": "pass", "verilator": "missing"}
    assert "t_b" in vs[0]["msg"]


def test_simdiff_skipped_against_pass_is_a_mismatch():
    vs, _ = check_cover.simdiff({"icarus": {"t": _res(False, True)},
                                 "verilator": {"t": _res(True)}})
    assert [v["kind"] for v in vs] == ["sim_mismatch"]


def test_simdiff_with_no_tests_is_an_error():
    with pytest.raises(check_cover.CheckError):
        check_cover.simdiff({"icarus": {}, "verilator": {}})


def test_sim_mismatch_routes_to_rtl_and_has_a_remediation():
    import cluster_violations
    assert cluster_violations.fixer_for("sim_mismatch") == "rtl"
    assert (REPO / "skills" / "vde" / "reference" / "remediations"
            / "sim_mismatch.md").is_file()


@pytest.mark.slow
def test_blocking_race_is_a_sim_mismatch_naming_the_test(tmp_path, capsys):
    ws = make_ws(tmp_path, RTL_RACE)
    (ws / "tb" / "test_top.py").write_text(TB_RACE, encoding="utf-8")
    code = check_cover.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    errs = [v for v in out["violations"] if v["severity"] == "error"]
    assert [(v["kind"], v["module"]) for v in errs] == [
        ("sim_mismatch", "test_prev_lags_count")], out
    assert errs[0]["results"] == {"icarus": "fail", "verilator": "pass"}
    assert out["simdiff"]["agree"] is False
