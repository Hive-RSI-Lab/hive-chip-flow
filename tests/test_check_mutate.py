"""engine/scripts/check_mutate.py: the mutate gate (docs/design.md 1.5's
mutate row). Drives REAL mcy + yosys + cocotb-on-Icarus through the eda
image - not hermetic, needs `eda python -m pytest`, and is the slowest gate
in the suite (one build+sim per mutant); kept to a small --size here so the
whole file stays well under tests/check.sh's budget."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
SCRIPTS = ENGINE / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))

import check_mutate  # noqa: E402

RTL = """\
module top (input wire clk, input wire rst, output reg [3:0] count);
  always @(posedge clk) count <= rst ? 4'd0 : count + 4'd1;
endmodule
"""

SPEC = """\
top: top
requirements:
  - id: REQ-WRAP
    text: count wraps 15 -> 0
    check: sim
ports:
  clk: {dir: input}
  rst: {dir: input}
  count: {dir: output}
"""

# a real, discriminating testbench: checks every cycle's value. Drives and
# samples right after a FallingEdge, never RisingEdge (same discipline as
# corpus/vde/counter8/tb/test_counter8.py's own note): a write scheduled
# right at a RisingEdge races the DUT's own posedge NBA update, and check_
# mutate.py's own check_baseline() now catches exactly that kind of
# flakiness - this fixture used to fail mcy's "-none" baseline (an
# unrelated race, not a real testbench defect) under the yosys techmap
# round-trip mutate_runner.py puts every mutant, baseline included,
# through.
TB_STRONG = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

# req: REQ-WRAP
@cocotb.test()
async def test_counts_every_cycle(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    await FallingEdge(dut.clk)
    dut.rst.value = 1
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    prev = int(dut.count.value)
    for _ in range(10):
        await FallingEdge(dut.clk)
        cur = int(dut.count.value)
        assert cur == (prev + 1) % 16, f"expected {(prev + 1) % 16} got {cur}"
        prev = cur
"""

# gates.yaml's named fault for `mutate`: "a testbench that asserts nothing".
TB_ASSERTS_NOTHING = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

# req: REQ-WRAP
@cocotb.test()
async def test_does_nothing(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    for _ in range(10):
        await RisingEdge(dut.clk)
"""

# a tb that doesn't even import - every mutant, baseline included, crashes
# in mutate_runner.py's own build/test step and is scored "FAIL"/"KILLED"
# for a reason that has nothing to do with the design.
TB_SYNTAX_ERROR = """\
import cocotb

def broken(
"""

# small on purpose: this is the slow gate, and the unit test only needs
# enough mutants to exercise the kill-rate machinery, not statistical rigor.
SMALL_SIZE = 6


def make_ws(tmp_path: Path, tb_text: str) -> Path:
    ws = tmp_path / "ws"
    (ws / "rtl").mkdir(parents=True)
    (ws / "spec").mkdir(parents=True)
    (ws / "tb").mkdir(parents=True)
    (ws / "log").mkdir(parents=True)
    (ws / "rtl" / "top.v").write_text(RTL, encoding="utf-8")
    (ws / "spec" / "spec.yaml").write_text(SPEC, encoding="utf-8")
    (ws / "tb" / "test_top.py").write_text(tb_text, encoding="utf-8")
    return ws


@pytest.mark.slow
def test_strong_testbench_kills_most_mutants(tmp_path, capsys):
    ws = make_ws(tmp_path, TB_STRONG)
    code = check_mutate.main(["--workspace", str(ws), "--size", str(SMALL_SIZE),
                              "--seed", "1"])
    out = json.loads(capsys.readouterr().out)
    assert out["total_mutants"] > 0, out
    assert out["kill_rate"] >= 0.5, out
    assert "wall_s" in out
    assert code in (0, 1)   # a real seed may or may not clear 0.9 at size=6


@pytest.mark.slow
def test_testbench_that_asserts_nothing_fails_mutate(tmp_path, capsys):
    ws = make_ws(tmp_path, TB_ASSERTS_NOTHING)
    code = check_mutate.main(["--workspace", str(ws), "--size", str(SMALL_SIZE),
                              "--seed", "1"])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert out["kill_rate"] == 0.0, out
    kinds = {v["kind"] for v in out["violations"]}
    assert "kill_rate_below_threshold" in kinds


@pytest.mark.slow
def test_tb_that_does_not_import_fails_via_the_baseline(tmp_path, capsys):
    # every crashed run counts as a "kill" under mcy's own [logic] block -
    # without check_baseline(), this passed at kill_rate 1.0.
    ws = make_ws(tmp_path, TB_SYNTAX_ERROR)
    code = check_mutate.main(["--workspace", str(ws), "--size", str(SMALL_SIZE),
                              "--seed", "1"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert out["status"] == "error"
    assert "unmutated design fails the visible tests" in out.get("remediation", "")


# the ece298a PLL PFD's shape: a PDK delay cell (and its port stub) only
# under SYNTHESIS, a behavioural stand-in otherwise. Sim never defines
# SYNTHESIS; yosys's read_verilog does unless told -nosynthesis.
CELL_STUB = """\
(* blackbox *)
module gf180mcu_fd_sc_mcu7t5v0__dlya_1 (input wire I, output wire Z);
endmodule
"""
RTL_CELL_BODY = """\
module top (input wire clk, input wire rst, output wire [3:0] count);
  reg [3:0] q;
  wire b0;
  always @(posedge clk) q <= rst ? 4'd0 : q + 4'd1;
{cell}
  assign count = {{q[3:1], b0}};
endmodule
"""
CELL = "  gf180mcu_fd_sc_mcu7t5v0__dlya_1 dly0 (.I(q[0]), .Z(b0));"
RTL_CELL_UNDER_SYNTHESIS = RTL_CELL_BODY.format(
    cell=f"`ifdef SYNTHESIS\n{CELL}\n`else\n  assign b0 = q[0];\n`endif"
) + f"`ifdef SYNTHESIS\n{CELL_STUB}`endif\n"
RTL_CELL_ALWAYS = RTL_CELL_BODY.format(cell=CELL) + CELL_STUB


@pytest.mark.slow
def test_pdk_cell_under_synthesis_mutates_the_behavioural_model(tmp_path, capsys):
    # before -nosynthesis every mutant, baseline included, kept the cell
    # and died in Icarus with "Unknown module type".
    ws = make_ws(tmp_path, TB_STRONG)
    (ws / "rtl" / "top.v").write_text(RTL_CELL_UNDER_SYNTHESIS, encoding="utf-8")
    code = check_mutate.main(["--workspace", str(ws), "--size", str(SMALL_SIZE),
                              "--seed", "1"])
    out = json.loads(capsys.readouterr().out)
    assert code in (0, 1), out
    assert out["total_mutants"] > 0, out
    assert out["kill_rate"] >= 0.5, out


@pytest.mark.slow
def test_baseline_that_does_not_build_says_so(tmp_path, capsys):
    ws = make_ws(tmp_path, TB_STRONG)
    (ws / "rtl" / "top.v").write_text(RTL_CELL_ALWAYS, encoding="utf-8")
    code = check_mutate.main(["--workspace", str(ws), "--size", str(SMALL_SIZE),
                              "--seed", "1"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    rem = out.get("remediation", "")
    assert "unmutated design did not build" in rem, out
    assert "Icarus" in rem, out
    assert "fails the visible tests" not in rem, out


# sensor_counted_digital's shape: one process updates data, then valid, and
# the tb reads data on RisingEdge(valid) - right on the RTL, where the two
# nonblocking updates land in statement order. Through the yosys round trip
# each flop got its own always block and Icarus ran valid's first, so the
# unmutated design read the old data and the gate could never pass it.
RTL_STROBE = """\
module top (input wire clk, input wire rst, output reg [3:0] data,
            output reg valid);
  always @(posedge clk) begin
    if (rst) begin
      data  <= 4'd0;
      valid <= 1'b0;
    end else begin
      data  <= data + 4'd1;
      valid <= (data == 4'd4);
    end
  end
endmodule
"""
TB_STROBE = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge

# req: REQ-WRAP
# bounded: a mutant that never raises valid must fail, not hang the run
@cocotb.test(timeout_time=2, timeout_unit="us")
async def test_data_on_valid(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.rst.value = 1
    await FallingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.valid)
    assert int(dut.data.value) == {want}, int(dut.data.value)
"""


@pytest.mark.slow
def test_output_read_on_another_outputs_edge_passes_the_baseline(tmp_path, capsys):
    ws = make_ws(tmp_path, TB_STROBE.format(want=5))
    (ws / "rtl" / "top.v").write_text(RTL_STROBE, encoding="utf-8")
    # this tb checks one moment, so mutants survive: keep their proofs short
    code = check_mutate.main(["--workspace", str(ws), "--size", str(SMALL_SIZE),
                              "--seed", "1", "--pdr-timeout", "5"])
    out = json.loads(capsys.readouterr().out)
    assert code in (0, 1), out
    assert out["total_mutants"] > 0, out


@pytest.mark.slow
def test_strobed_baseline_that_really_fails_is_still_refused(tmp_path, capsys):
    ws = make_ws(tmp_path, TB_STROBE.format(want=9))
    (ws / "rtl" / "top.v").write_text(RTL_STROBE, encoding="utf-8")
    code = check_mutate.main(["--workspace", str(ws), "--size", str(SMALL_SIZE),
                              "--seed", "1"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "unmutated design fails the visible tests" in out["remediation"]


REGROUP_RTL = """\
module top (input wire clk, input wire rst, output reg [1:0] data,
            output reg valid, output reg other);
  always @(posedge clk) begin
    data  <= 2'd1;
    valid <= 1'b1;
  end
  always @(negedge clk) other <= 1'b1;
endmodule
"""


def test_regroup_flops_orders_one_clock_by_the_rtl(tmp_path):
    import mutate_runner
    rtl = tmp_path / "top.v"
    rtl.write_text(REGROUP_RTL, encoding="utf-8")
    src = f'  (* src = "{rtl}:3.3-6.6" *)'
    net = "\n".join([
        "module top(clk, rst, data, valid, other);",
        src, "  always @(posedge clk)", "    valid <= 1'h1;",
        src, "  always @(posedge clk)", "    data[1] <= 1'h0;",
        f'  (* src = "{rtl}:7.3-7.42" *)',
        "  always @(negedge clk)", "    other <= 1'h1;",
        src, "  always @(posedge clk)", "    data[0] <= 1'h1;",
        "  always @*", "    t = data;",
        "  always @(posedge clk)", "    t2 = data;",
        "endmodule", ""])
    got = mutate_runner.regroup_flops(net)
    # kept: the posedge flops are one block, data (line 4) before valid (5)
    assert ("  always @(posedge clk) begin\n    data[1] <= 1'h0;\n"
            "    data[0] <= 1'h1;\n    valid <= 1'h1;\n  end") in got
    # suppressed: another edge, a combinational block and a blocking
    # assignment each stay as they were
    assert "  always @(negedge clk) begin\n    other <= 1'h1;\n  end" in got
    assert "  always @*\n    t = data;" in got
    assert "  always @(posedge clk)\n    t2 = data;" in got
    assert got.count("always @(posedge clk) begin") == 1
    assert "src" not in got


def test_regroup_flops_keeps_each_flop_in_its_own_module():
    import mutate_runner
    net = "\n".join([
        "module sub(clk, a, r);",
        "  always @(posedge clk)", "    r <= a;",
        "endmodule",
        "module top(clk, d, q);",
        "  always @(posedge clk)", "    q <= d;",
        "  always @(posedge clk)", "    p <= d;",
        "endmodule", ""])
    got = mutate_runner.regroup_flops(net)
    sub, top = got.split("endmodule")[:2]
    # kept: top's two same-edge flops merge inside top
    assert "  always @(posedge clk) begin\n    q <= d;\n    p <= d;\n  end" in top
    # suppressed: nothing crosses the module boundary either way
    assert "q <=" not in sub and "p <=" not in sub
    assert "  always @(posedge clk) begin\n    r <= a;\n  end" in sub
    assert "r <=" not in top


def test_regroup_flops_puts_the_block_after_every_flops_reg():
    # mutate -mode cnot1 on one count bit: write_verilog declared each
    # slice's reg right before its own block, and the merged block, left at
    # the first slice's place, named regs declared after it - Icarus
    # refused the netlist and a tb that asserts nothing "killed" the mutant.
    import mutate_runner
    net = "\n".join([
        "module top(clk, d, count);",
        "  reg s0;",
        "  always @(posedge clk)", "    s0 <= d;",
        "  assign count[0] = s0;",
        "  reg s1;",
        "  always @(posedge clk)", "    s1 <= d;",
        "  assign count[1] = s1;",
        "endmodule", ""])
    got = mutate_runner.regroup_flops(net)
    block = "  always @(posedge clk) begin\n    s0 <= d;\n    s1 <= d;\n  end"
    # kept: one block, after both declarations and right before endmodule
    assert block + "\nendmodule" in got
    assert got.index("reg s1;") < got.index(block)
    # suppressed: nothing of the merged block is left at the first slice
    assert got.count("always @(posedge clk)") == 1


def test_regroup_flops_keeps_a_fragment_without_endmodule():
    import mutate_runner
    got = mutate_runner.regroup_flops(
        "  always @(posedge clk)\n    q <= d;\n  assign y = q;")
    # kept: the flop survives even with no endmodule to put it before
    assert "  always @(posedge clk) begin\n    q <= d;\n  end" in got
    # suppressed: nothing else is dropped or duplicated
    assert "  assign y = q;" in got and got.count("q <= d;") == 1


def test_no_tb_modules_is_an_error(tmp_path, capsys):
    ws = make_ws(tmp_path, TB_STRONG)
    (ws / "tb" / "test_top.py").unlink()
    code = check_mutate.main(["--workspace", str(ws), "--size", str(SMALL_SIZE)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2
    assert "no test_*.py modules" in out["remediation"]


def test_classify_reset_removed_and_output_stuck_and_inverted():
    ports = {"count"}
    assert check_mutate.classify(
        "mutate -mode const0 -module top -cell x -port Q -wire rst", ports
    ) == "reset_removed"
    assert check_mutate.classify(
        "mutate -mode const1 -module top -cell x -port Q -wire count", ports
    ) == "output_stuck"
    assert check_mutate.classify(
        "mutate -mode inv -module top -cell x -port S", ports
    ) == "condition_inverted"
    assert check_mutate.classify(
        "mutate -mode cnot0 -module top -cell x -port A -ctrlbit 0", ports
    ) == "conditional_stuck"
    assert check_mutate.classify("mutate -mode none", ports) is None


# ---- equivalent mutants ----------------------------------------------------
# y is registered (a == 5). 5 is 4'b0101, so forcing B's bit 0 to 1 is the
# value it already has (equivalent - no test can kill it), and forcing bit 1
# to 1 turns the compare into (a == 7) (a real, killable change).
EQ_RTL = """\
module top (input wire clk, input wire [3:0] a, output reg y);
  always @(posedge clk) y <= (a == 4'd5);
endmodule
"""


def write_il() -> str:
    """The write_rtlil the gate itself uses (-readable where yosys takes
    it), so a test that greps cell names reads the same plain names."""
    return check_mutate.checklib.write_rtlil()


def make_design_il(tmp_path: Path) -> tuple[Path, str, str]:
    """design.il the way mcy's own [script] makes it, plus the $eq and
    $dff cell names mutate lines address."""
    import re
    import subprocess
    (tmp_path / "top.v").write_text(EQ_RTL, encoding="utf-8")
    il = tmp_path / "design.il"
    subprocess.run([str(check_mutate.EDA_BIN), "yosys", "-q", "-p",
                    f"read_verilog -sv {tmp_path / 'top.v'}; hierarchy -top "
                    f"top; proc; {write_il()} {il}"], check=True)
    text = il.read_text(encoding="utf-8")
    eq = re.search(r"cell \$eq (\S+)", text).group(1)
    dff = re.search(r"cell \$dff (\S+)", text).group(1)
    return il, eq, dff


@pytest.mark.slow
def test_equivalent_mutant_is_proven(tmp_path):
    il, eq, _ = make_design_il(tmp_path)
    proven, why = check_mutate.prove_equivalent(
        il, f"mutate -mode const1 -module top -cell {eq} -port B -portbit 0",
        tmp_path / "m")
    assert proven, why
    assert why == check_mutate.PROVEN + "signal induction"


@pytest.mark.slow
def test_non_equivalent_survivor_is_not_proven(tmp_path):
    il, eq, _ = make_design_il(tmp_path)
    proven, why = check_mutate.prove_equivalent(
        il, f"mutate -mode const1 -module top -cell {eq} -port B -portbit 1",
        tmp_path / "m")
    assert not proven, why
    # a base-case counterexample is a real difference: no pdr attempt
    assert "pdr" not in why and not (tmp_path / "m" / "pdr").exists()


@pytest.mark.slow
def test_inverted_clock_is_outside_the_proof(tmp_path):
    # the sat model steps every FF on one implicit clock and never reads a
    # CLK net, so the equiv flow alone "proves" this one - single_clock()
    # is what refuses it.
    il, _, dff = make_design_il(tmp_path)
    proven, why = check_mutate.prove_equivalent(
        il, f"mutate -mode inv -module top -cell {dff} -port CLK -portbit 0",
        tmp_path / "m")
    assert not proven
    assert "clock" in why


@pytest.mark.slow
def test_yosys_error_and_timeout_are_not_proofs(tmp_path):
    il, eq, _ = make_design_il(tmp_path)
    proven, why = check_mutate.prove_equivalent(
        il, "mutate -mode const1 -module top -cell nosuchcell -port B "
        "-portbit 0", tmp_path / "bad")
    assert not proven, why
    proven, why = check_mutate.prove_equivalent(
        il, f"mutate -mode const1 -module top -cell {eq} -port B -portbit 0",
        tmp_path / "slow", timeout=0.01)
    assert not proven
    assert "timeout" in why


# ---- equivalent only on reachable states ------------------------------------
# count runs 0..20 and wraps. 20 is 8'b00010100, so forcing the compare's A
# bit 7 to 0 also wraps at 148 - a value count never reaches (equivalent),
# but the chain 21..147 is far longer than EQUIV_DEPTH, so induction from an
# arbitrary state fails. Forcing A bit 3 to 1 means it never wraps: a real
# difference, but only at cycle ~21, past the base case's depth.
REACH_RTL = """\
module top (input wire clk, input wire rst, output reg [7:0] count);
  always @(posedge clk) count <= (rst || count == 8'd20) ? 8'd0 : count + 8'd1;
endmodule
"""


def make_reach_il(tmp_path: Path) -> tuple[Path, str]:
    import re
    import subprocess
    (tmp_path / "reach.v").write_text(REACH_RTL, encoding="utf-8")
    il = tmp_path / "reach.il"
    subprocess.run([str(check_mutate.EDA_BIN), "yosys", "-q", "-p",
                    f"read_verilog -sv {tmp_path / 'reach.v'}; hierarchy -top "
                    f"top; proc; {write_il()} {il}"], check=True)
    return il, re.search(r"cell \$eq (\S+)", il.read_text()).group(1)


@pytest.mark.slow
def test_reachable_only_equivalent_is_proven_by_pdr(tmp_path):
    il, eq = make_reach_il(tmp_path)
    proven, why = check_mutate.prove_equivalent(
        il, f"mutate -mode const0 -module top -cell {eq} -port A -portbit 7",
        tmp_path / "m")
    assert proven, why
    assert why == check_mutate.PROVEN + "pdr"   # induction alone failed


@pytest.mark.slow
def test_non_equivalent_past_the_base_case_is_not_proven_by_pdr(tmp_path):
    il, eq = make_reach_il(tmp_path)
    proven, why = check_mutate.prove_equivalent(
        il, f"mutate -mode const1 -module top -cell {eq} -port A -portbit 3",
        tmp_path / "m")
    assert not proven
    assert "induction step failed" in why and "pdr: FAIL" in why, why


# ---- hidden state: only the signal-matched induction proves it ------------
# the output is a wrap pulse, so two copies whose counters differ can agree
# on it for up to 20 cycles - longer than EQUIV_DEPTH - and the outputs-only
# induction step fails; with every matched signal compared the counters
# themselves must agree, and the step holds. 20 is 8'b00010100: forcing a
# compare's B bit 0 to 0 changes nothing, forcing it to 1 compares with 21.
HIDDEN_RTL = """\
module top (input wire clk, input wire rst, output wire p);
  reg [7:0] count;
  always @(posedge clk) count <= (rst || count == 8'd20) ? 8'd0 : count + 8'd1;
  assign p = (count == 8'd20);
endmodule
"""


def make_hidden_il(tmp_path: Path) -> tuple[Path, list[str]]:
    import re
    import subprocess
    (tmp_path / "hidden.v").write_text(HIDDEN_RTL, encoding="utf-8")
    il = tmp_path / "hidden.il"
    subprocess.run([str(check_mutate.EDA_BIN), "yosys", "-q", "-p",
                    f"read_verilog -sv {tmp_path / 'hidden.v'}; hierarchy -top "
                    f"top; proc; {write_il()} {il}"], check=True)
    return il, re.findall(r"cell \$eq (\S+)", il.read_text())


@pytest.mark.slow
def test_hidden_state_equivalent_is_proven_by_signal_induction(tmp_path):
    il, eqs = make_hidden_il(tmp_path)
    assert eqs
    for eq in eqs:
        proven, why = check_mutate.prove_equivalent(
            il, f"mutate -mode const0 -module top -cell {eq} -port B -portbit 0",
            tmp_path / f"eq_{eq.strip(chr(92)).replace('$', '_')}",
            pdr_timeout=5)
        assert proven, why
        assert why == check_mutate.PROVEN + "signal induction"


@pytest.mark.slow
def test_hidden_state_real_difference_is_not_proven(tmp_path):
    il, eqs = make_hidden_il(tmp_path)
    for eq in eqs:
        proven, why = check_mutate.prove_equivalent(
            il, f"mutate -mode const1 -module top -cell {eq} -port B -portbit 0",
            tmp_path / f"ne_{eq.strip(chr(92)).replace('$', '_')}",
            pdr_timeout=30)
        assert not proven, why


@pytest.mark.slow
def test_pdr_timeout_is_not_a_proof(tmp_path):
    il, eq = make_reach_il(tmp_path)
    proven, why = check_mutate.prove_equivalent(
        il, f"mutate -mode const0 -module top -cell {eq} -port A -portbit 7",
        tmp_path / "m", pdr_timeout=0.01)
    assert not proven
    assert "pdr" in why and "timeout" in why.lower(), why


# ---- the pdr proofs share one budget (#82e) ----------------------------------
def test_pdr_budget_splits_what_is_left_over_unfinished_waves():
    now = [0.0]
    b = check_mutate.PdrBudget(120, 1800, pending=4, jobs=2,
                               clock=lambda: now[0])
    assert b.take() == 60          # 4 proofs in 2 waves share 120 s
    now[0] = 60
    b.finish()
    b.finish()
    assert b.take() == 60          # 60 s left, one wave left
    capped = check_mutate.PdrBudget(1000, 30, pending=1, jobs=1,
                                    clock=lambda: 0.0)
    assert capped.take() == 30     # never more than --pdr-timeout


def test_pdr_budget_spent_gives_zero_not_a_sliver():
    now = [0.0]
    b = check_mutate.PdrBudget(100, 1800, pending=1, jobs=1,
                               clock=lambda: now[0])
    now[0] = 100 - check_mutate.PDR_MIN_S / 2
    assert b.take() == 0
    now[0] = 500
    assert b.take() == 0


def test_proof_budget_flag_defaults_to_the_constant():
    assert check_mutate.parse_args(["--workspace", "w"]).proof_budget \
        == check_mutate.PROOF_BUDGET_S
    assert check_mutate.parse_args(
        ["--workspace", "w", "--proof-budget", "600"]).proof_budget == 600


@pytest.mark.slow
def test_spent_proof_budget_leaves_a_survivor_not_a_proof(tmp_path):
    # the same reachable-only mutant pdr proves above, with no budget left
    il, eq = make_reach_il(tmp_path)
    mutant = {"id": 1, "survived": True,
              "mutation": f"mutate -mode const0 -module top -cell {eq} "
                          "-port A -portbit 7"}
    proofs = check_mutate.prove_survivors(il, [mutant], tmp_path / "e", 1,
                                          budget_s=0)
    assert not proofs[1].startswith(check_mutate.PROVEN), proofs
    assert check_mutate.BUDGET_CUT in proofs[1], proofs
    assert not (tmp_path / "e" / "1" / "pdr").exists()
    # and with a budget it is proven, as before
    proofs = check_mutate.prove_survivors(il, [mutant], tmp_path / "f", 1,
                                          budget_s=120)
    assert proofs[1] == check_mutate.PROVEN + "pdr", proofs


# ---- equivalence is on the outputs only -------------------------------------
# t counts every cycle but only its bit 0 reaches the output. Forcing the
# adder's result bit 2 to 1 changes t's own sequence (an internal register
# that now differs from the reference) yet leaves y identical from reset:
# equivalent, and the old per-signal base case refused exactly this.
# Forcing result bit 0 to 1 sticks t[0], so y differs a cycle after reset.
INTERNAL_RTL = """\
module top (input wire clk, input wire rst, output reg y);
  reg [3:0] t;
  always @(posedge clk) begin
    t <= rst ? 4'd0 : t + 4'd1;
    y <= rst ? 1'b0 : t[0];
  end
endmodule
"""


def make_internal_il(tmp_path: Path) -> tuple[Path, str]:
    import re
    import subprocess
    (tmp_path / "internal.v").write_text(INTERNAL_RTL, encoding="utf-8")
    il = tmp_path / "internal.il"
    subprocess.run([str(check_mutate.EDA_BIN), "yosys", "-q", "-p",
                    f"read_verilog -sv {tmp_path / 'internal.v'}; hierarchy "
                    f"-top top; proc; {write_il()} {il}"], check=True)
    return il, re.search(r"cell \$add (\S+)", il.read_text()).group(1)


@pytest.mark.slow
def test_internal_difference_with_identical_outputs_is_proven(tmp_path):
    il, add = make_internal_il(tmp_path)
    proven, why = check_mutate.prove_equivalent(
        il, f"mutate -mode const1 -module top -cell {add} -port Y -portbit 2",
        tmp_path / "m")
    assert proven, why


@pytest.mark.slow
def test_output_difference_from_reset_is_not_proven(tmp_path):
    il, add = make_internal_il(tmp_path)
    proven, why = check_mutate.prove_equivalent(
        il, f"mutate -mode const1 -module top -cell {add} -port Y -portbit 0",
        tmp_path / "m")
    assert not proven, why
    assert "base case" in why and not (tmp_path / "m" / "pdr").exists(), why


# ---- two clocks at the top, one inside the mutated module --------------------
# sub is EQ_RTL on its own clock; the top adds a second clock domain, so the
# whole-top proof refuses every mutant on the clock model. Scoped to sub
# alone, the bit-0 mutant is proven (as in test_equivalent_mutant_is_proven)
# and the bit-1 one, a real change, is not.
TWO_CLK_RTL = """\
module sub (input wire clk, input wire [3:0] a, output reg y);
  always @(posedge clk) y <= (a == 4'd5);
endmodule
module top (input wire clk_a, input wire clk_b, input wire [3:0] a,
            input wire d, output wire y, output reg q);
  sub u_sub (.clk(clk_a), .a(a), .y(y));
  always @(posedge clk_b) q <= d;
endmodule
"""


def make_two_clock_il(tmp_path: Path) -> tuple[Path, str]:
    import re
    import subprocess
    (tmp_path / "two.v").write_text(TWO_CLK_RTL, encoding="utf-8")
    il = tmp_path / "two.il"
    subprocess.run([str(check_mutate.EDA_BIN), "yosys", "-q", "-p",
                    f"read_verilog -sv {tmp_path / 'two.v'}; hierarchy -top "
                    f"top; proc; {write_il()} {il}"], check=True)
    return il, re.search(r"cell \$eq (\S+)", il.read_text()).group(1)


@pytest.mark.slow
def test_two_clock_top_equivalent_mutant_is_proven_at_its_module(tmp_path):
    il, eq = make_two_clock_il(tmp_path)
    mutation = f"mutate -mode const1 -module sub -cell {eq} -port B -portbit 0"
    whole, why = check_mutate.prove_whole(il, mutation, tmp_path / "w")
    assert not whole and why == check_mutate.CLOCK_REFUSED, why
    proven, why = check_mutate.prove_equivalent(il, mutation, tmp_path / "m")
    assert proven, why
    assert why == (check_mutate.PROVEN + "signal induction"
                   + check_mutate.MODULE_SCOPE.format("sub")), why


@pytest.mark.slow
def test_two_clock_top_real_difference_is_not_proven_at_its_module(tmp_path):
    il, eq = make_two_clock_il(tmp_path)
    proven, why = check_mutate.prove_equivalent(
        il, f"mutate -mode const1 -module sub -cell {eq} -port B -portbit 1",
        tmp_path / "m")
    assert not proven, why
    assert "module sub alone" in why and "base case" in why, why


def test_mutant_in_the_top_itself_gets_no_module_retry(tmp_path, monkeypatch):
    calls = []

    def fake_whole(design_il, mutation, work, timeout=0, pdr_timeout=0,
                   top="-auto-top"):
        calls.append(top)
        return False, check_mutate.CLOCK_REFUSED

    il = tmp_path / "d.il"
    il.write_text("attribute \\top 1\nmodule \\top\nend\n", encoding="utf-8")
    monkeypatch.setattr(check_mutate, "prove_whole", fake_whole)
    monkeypatch.setattr(check_mutate, "clock_refusal",
                        lambda work: check_mutate.CLOCK_REFUSED)
    proven, _ = check_mutate.prove_equivalent(
        il, "mutate -mode inv -module top -cell x -port A", tmp_path / "m")
    assert not proven and calls == ["-auto-top"]
    proven, why = check_mutate.prove_equivalent(
        il, "mutate -mode inv -module sub -cell x -port A", tmp_path / "n")
    assert not proven and calls[1:] == ["-auto-top", "-top sub"]
    assert "module sub alone" in why

def test_pdr_gets_thirty_minutes_by_default():
    # gate.py and jobs.py call run(["--workspace", ws]) with no options,
    # so this default is what a jobs.py-launched mutate gate gets.
    assert check_mutate.PDR_TIMEOUT_S == 1800
    assert check_mutate.parse_args(["--workspace", "w"]).pdr_timeout == 1800
    assert check_mutate.parse_args(
        ["--workspace", "w", "--pdr-timeout", "60"]).pdr_timeout == 60


def _mutant(mid, cls, killed):
    return {"id": mid, "mutation": f"mutate -mode x {mid}", "class": cls,
            "killed": killed, "survived": not killed, "src": None}


def test_score_excludes_equivalent_mutants_from_the_kill_rate():
    ms = ([_mutant(i, "stuck_other", True) for i in range(2, 11)]
          + [_mutant(11, "stuck_other", False),
             _mutant(12, "output_stuck", False)])
    facts, violations = check_mutate.score(ms, set())
    assert facts["kill_rate"] == round(9 / 11, 4)
    assert "kill_rate_below_threshold" in {v["kind"] for v in violations}

    facts, violations = check_mutate.score(ms, {11, 12})
    assert facts["kill_rate"] == 1.0
    assert facts["scored_mutants"] == 9 and facts["total_mutants"] == 11
    assert facts["equivalent"] == 2 and facts["equivalent_ids"] == [11, 12]
    assert facts["survived"] == 0
    kinds = {v["kind"]: v["severity"] for v in violations}
    # a must-kill class that is proven equivalent is info, not an error
    assert kinds == {"equivalent_stuck_other": "info",
                     "equivalent_output_stuck": "info"}


def test_score_refuses_when_every_mutant_is_equivalent():
    ms = [_mutant(2, "stuck_other", False)]
    with pytest.raises(check_mutate.CheckError, match="nothing left"):
        check_mutate.score(ms, {2})


# --- spec/mutant_rulings.yaml: an owner-ruled survivor, one at a time -----
# run() with mcy, its database and the prover stubbed out: fast, no tools.

def make_stubbed_run(tmp_path, monkeypatch, mutants, rulings, proven=()):
    ws = make_ws(tmp_path, TB_STRONG)
    if rulings is not None:
        (ws / "spec" / "mutant_rulings.yaml").write_text(rulings,
                                                         encoding="utf-8")
    root = tmp_path / "toolchain"
    (root / check_mutate.MCY_REL).parent.mkdir(parents=True)
    (root / check_mutate.MCY_REL).write_text("", encoding="utf-8")
    monkeypatch.setattr(check_mutate, "toolchain_root", lambda: root)
    monkeypatch.setattr(check_mutate, "run_mcy", lambda *a, **k: None)
    monkeypatch.setattr(check_mutate, "count_points", lambda *a: 100)
    monkeypatch.setattr(check_mutate, "check_baseline", lambda *a: None)
    monkeypatch.setattr(check_mutate, "read_mutants", lambda *a: mutants)
    sent: list[int] = []

    def fake_prove(design_il, ms, work, jobs, pdr_timeout=0, budget_s=0):
        todo = [m["id"] for m in ms if m["survived"]]
        sent.extend(todo)
        return {mid: (check_mutate.PROVEN + "induction" if mid in proven
                      else "outputs differ from reset (base case)")
                for mid in todo}

    monkeypatch.setattr(check_mutate, "prove_survivors", fake_prove)
    # The cause probe simulates each survivor (about 2 s of CPU apiece);
    # tests of rulings and scoring don't read its causes.
    monkeypatch.setattr(check_mutate, "survivor_causes",
                        lambda *a, **k: ({}, None))
    return ws, sent


RULE_11 = """\
equivalent:
  - id: 11
    ruling: "owner, 2026-09-25"
    evidence: "the flop it inverts never reaches an output"
"""


def _nine_killed_plus(*extra):
    return [_mutant(i, "stuck_other", True) for i in range(2, 11)] + list(extra)


def test_a_ruled_survivor_leaves_the_kill_rate_without_the_prover(tmp_path, monkeypatch, capsys):
    ms = _nine_killed_plus(_mutant(11, "output_stuck", False),
                           _mutant(12, "stuck_other", False))
    ws, sent = make_stubbed_run(tmp_path, monkeypatch, ms, RULE_11)
    code = check_mutate.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert sent == [12]                          # 11 never reached the prover
    assert out["equivalent_ids"] == [11]
    assert out["equivalent_by"] == {
        "11": "accepted by owner ruling: owner, 2026-09-25"}
    assert out["kill_rate"] == 0.9               # 9 / (11 - 1)
    sev = {v["kind"]: v["severity"] for v in out["violations"]}
    # the ruled must-kill survivor is info; the unruled one still reported
    assert sev == {"equivalent_output_stuck": "info",
                   "survivor_stuck_other": "info"}
    assert "12" in out["unproven_survivors"]
    assert code == 1, out


def test_an_unruled_must_kill_survivor_still_fails(tmp_path, monkeypatch, capsys):
    ms = _nine_killed_plus(_mutant(11, "output_stuck", False))
    ws, sent = make_stubbed_run(tmp_path, monkeypatch, ms, None)
    check_mutate.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert sent == [11]
    assert out["equivalent_ids"] == []
    assert {v["kind"]: v["severity"] for v in out["violations"]} == {
        "survivor_output_stuck": "error"}


def test_a_ruling_for_a_killed_mutant_is_refused(tmp_path, monkeypatch, capsys):
    ms = _nine_killed_plus(_mutant(11, "output_stuck", True))
    ws, _ = make_stubbed_run(tmp_path, monkeypatch, ms, RULE_11)
    code = check_mutate.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "killed" in out["error"] and out.get("remediation")


def test_a_ruling_for_an_unknown_mutant_is_refused(tmp_path, monkeypatch, capsys):
    ws, _ = make_stubbed_run(tmp_path, monkeypatch, _nine_killed_plus(),
                             RULE_11)
    code = check_mutate.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "not a mutant this run generated" in out["error"]


def test_below_spread_is_refused_for_mutate(tmp_path, monkeypatch, capsys):
    rulings = RULE_11 + """\
below_spread:
  - id: 12
    netlist_line: "x"
    measure: f
    delta: 0.0
    sigma: 0.1
    ruling: "owner, 2026-09-25"
"""
    ms = _nine_killed_plus(_mutant(11, "output_stuck", False))
    ws, sent = make_stubbed_run(tmp_path, monkeypatch, ms, rulings)
    code = check_mutate.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "below_spread" in out["error"] and sent == []


def _at(mid, cls, src="rtl/x.v:40.5-40.30"):
    m = _mutant(mid, cls, False)
    m["mutation"] = f"mutate -mode inv -src {src} -wire q {mid}"
    m["src"] = src.split(":")[0]
    return m


def _ruled_at(tmp_path, monkeypatch, capsys, cite):
    rulings = RULE_11 + (f"    src: {cite}\n" if cite else "")
    ms = _nine_killed_plus(_at(11, "output_stuck"))
    ws, sent = make_stubbed_run(tmp_path, monkeypatch, ms, rulings)
    code = check_mutate.main(["--workspace", str(ws)])
    return code, json.loads(capsys.readouterr().out), sent


@pytest.mark.parametrize("cite", ["x.v:32", "y.v:40", "x.v:41",
                                  "sub/x.v:40"])
def test_a_ruling_citing_other_code_fails(tmp_path, monkeypatch, capsys,
                                          cite):
    """#530: the mutant is at rtl/x.v:40; a ruling written for line 32
    (or another file) no longer rules it, so it is scored again."""
    code, out, sent = _ruled_at(tmp_path, monkeypatch, capsys, cite)
    assert code == 1, out
    wrong = [v for v in out["violations"]
             if v["kind"] == "mutant_ruling_wrong_line"]
    assert len(wrong) == 1 and wrong[0]["severity"] == "error", out
    assert wrong[0]["refs"] == ["11", cite]
    assert "rtl/x.v:40-40" in wrong[0]["msg"] and cite in wrong[0]["msg"]
    assert sent == [11] and out["equivalent_ids"] == []
    assert "survivor_output_stuck" in {v["kind"] for v in out["violations"]}


@pytest.mark.parametrize("cite", ["x.v:40", "rtl/x.v:40", None])
def test_a_ruling_at_its_mutants_line_or_with_no_src_rules_it(
        tmp_path, monkeypatch, capsys, cite):
    code, out, sent = _ruled_at(tmp_path, monkeypatch, capsys, cite)
    assert sent == [] and out["equivalent_ids"] == [11], out
    assert {v["kind"] for v in out["violations"]} == {
        "equivalent_output_stuck"}
    # info-only findings still exit 1, as for any ruled survivor
    assert code == 1 and out["counts"]["by_severity"] == {"info": 1}, out


def test_a_ruling_src_matches_any_of_the_mutants_ranges():
    m = _at(11, "output_stuck", "rtl/x.v:40.5-40.30")
    m["mutation"] += " -src rtl/x.v:30.1-34.9"
    rulings = {"equivalent": {11: {"id": 11, "ruling": "r",
                                   "evidence": "e", "src": "x.v:32"}}}
    assert check_mutate.ruling_line_violations(rulings, [m]) == ([], set())


# --- formal kills: a survivor of the tests run against formal/*.sv --------

def test_formal_fail_kills_a_survivor_and_records_killed_by():
    ms = [_mutant(2, "stuck_other", True), _mutant(3, "output_stuck", False),
          _mutant(4, "stuck_other", False)]
    check_mutate.apply_formal_kills(ms, {3: "FAIL", 4: "PASS"}, {})
    assert [m["killed_by"] for m in ms] == ["sim", "formal", None]
    assert ms[1]["killed"] and not ms[1]["survived"]
    assert ms[2]["survived"] and not ms[2]["killed"]


def test_timeout_or_error_is_not_a_formal_kill():
    ms = [_mutant(2, "stuck_other", False), _mutant(3, "stuck_other", False)]
    check_mutate.apply_formal_kills(ms, {2: "TIMEOUT", 3: "ERROR: x"}, {})
    assert all(m["survived"] and m["killed_by"] is None for m in ms)


def test_a_ruled_mutant_a_formal_assert_kills_is_refused():
    ms = [_mutant(11, "output_stuck", False)]
    with pytest.raises(check_mutate.CheckError, match="stale ruling"):
        check_mutate.apply_formal_kills(ms, {11: "FAIL"}, {11: "owner"})


def test_formal_kills_skip_says_why(tmp_path):
    ws = make_ws(tmp_path, TB_STRONG)
    ms = [_mutant(2, "stuck_other", False)]
    spec = {"top": "top", "formal": {"depth": 4}}
    il = tmp_path / "design.il"
    kills = lambda s: check_mutate.formal_kills(ws, s, il, ms, tmp_path / "w", 1)
    assert kills(spec) == ({}, f"no formal/*.sv in {ws}")
    (ws / "formal").mkdir()
    (ws / "formal" / "top_formal.sv").write_text("module top_formal; endmodule\n")
    assert kills({"top": "top"})[1] == "spec.yaml has no formal.depth"
    cut = {"top": "top", "formal": {"depth": 4, "async_reset_cuts": [
        {"signal": "dut.q", "why": "x"}]}}
    assert "async_reset_cuts" in kills(cut)[1]
    # nothing survived the tests: formal is never set up at all
    assert check_mutate.formal_kills(ws, spec, il, [_mutant(2, "x", True)],
                                     tmp_path / "w", 1) == ({}, None)


def test_a_formal_kill_raises_the_kill_rate(tmp_path, monkeypatch, capsys):
    ms = _nine_killed_plus(_mutant(11, "output_stuck", False))
    ws, sent = make_stubbed_run(tmp_path, monkeypatch, ms, None)
    monkeypatch.setattr(check_mutate, "formal_kills",
                        lambda *a: ({11: "FAIL"}, None))
    code = check_mutate.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert sent == [] and out["kill_rate"] == 1.0
    assert out["formal_kills"] == 1 and out["killed_by"]["11"] == "formal"
    assert out["killed_by"]["2"] == "sim" and out["formal_skipped"] is None


def make_counter8_ws(tmp_path: Path, tb_text: str | None = None) -> Path:
    src = ENGINE.parent / "corpus" / "vde" / "counter8"
    ws = tmp_path / "counter8"
    for sub in ("rtl", "tb", "formal"):
        shutil.copytree(src / sub, ws / sub)
    (ws / "spec").mkdir()
    shutil.copy(src / "spec.yaml", ws / "spec" / "spec.yaml")
    (ws / "log").mkdir()
    if tb_text is not None:
        (ws / "tb" / "test_counter8.py").write_text(tb_text, encoding="utf-8")
    return ws


# checks only count[0]: every mutant of the reset path above bit 0 passes
# it, and REQ_FORMAL_RESET in formal/counter8_formal.sv fails on it
TB_COUNTER8_LSB_ONLY = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge
from padreset import pad_reset


# req: REQ-WRAP
@cocotb.test()
async def test_lsb_toggles(dut):
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    await FallingEdge(dut.clk)
    await pad_reset(dut, dut.rst, 3)
    prev = int(dut.count.value) & 1
    for _ in range(300):
        await FallingEdge(dut.clk)
        cur = int(dut.count.value) & 1
        assert cur == prev ^ 1, f"count[0] stuck at {cur}"
        prev = cur
"""


@pytest.mark.slow
def test_a_mutant_the_tests_miss_is_killed_by_a_formal_assert(tmp_path, capsys):
    ws = make_counter8_ws(tmp_path, TB_COUNTER8_LSB_ONLY)
    check_mutate.main(["--workspace", str(ws), "--pdr-timeout", "60"])
    out = json.loads(capsys.readouterr().out)
    assert out["formal_skipped"] is None, out
    formal = [k for k, v in out["killed_by"].items() if v == "formal"]
    assert formal and out["formal_kills"] == len(formal), out
    assert out["killed"] == sum(1 for v in out["killed_by"].values() if v)


@pytest.mark.slow
def test_counter8_kill_rate_holds_with_formal_kills(tmp_path, capsys):
    ws = make_counter8_ws(tmp_path)
    check_mutate.main(["--workspace", str(ws), "--pdr-timeout", "60"])
    out = json.loads(capsys.readouterr().out)
    assert out["formal_skipped"] is None, out
    assert out["kill_rate"] == 1.0, out
    assert not out["survivors_by_class"], out


def test_a_ruling_on_a_mutant_a_formal_assert_kills_is_an_error(tmp_path, monkeypatch, capsys):
    ms = _nine_killed_plus(_mutant(11, "output_stuck", False))
    ws, sent = make_stubbed_run(tmp_path, monkeypatch, ms, RULE_11)
    monkeypatch.setattr(check_mutate, "formal_kills",
                        lambda *a: ({11: "FAIL"}, None))
    code = check_mutate.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and "stale ruling" in out["error"], out


# ---- sample size (#82b) ----------------------------------------------------

def test_sample_size_fixed_count_is_kept_and_clipped_to_the_points():
    assert check_mutate.sample_size(24, 280, 12, None) == (24, "fixed")
    assert check_mutate.sample_size("24", 280, 12, None) == (24, "fixed")
    assert check_mutate.sample_size(500, 280, 12, None) == (280, "fixed")


def test_sample_size_all_is_every_point():
    assert check_mutate.sample_size("all", 280, 12, None) == (280, "all")


def test_sample_size_auto_scales_with_the_design():
    # a small design: every point
    assert check_mutate.sample_size("auto", 52, 17, None) == (52, "auto")
    assert check_mutate.sample_size(None, 52, 17, None) == (52, "auto")
    # a short file with many points: the floor
    assert check_mutate.sample_size(None, 280, 12, None) == (20, "auto")
    # one per two lines
    assert check_mutate.sample_size(None, 8470, 313, None) == (157, "auto")
    # the wall-budget cap, default and from spec mutate.max
    assert check_mutate.sample_size(None, 31439, 2000, None) == (
        check_mutate.AUTO_MAX, "auto")
    assert check_mutate.sample_size(None, 8470, 313, 40) == (40, "auto")


@pytest.mark.parametrize("asked,cap", [(0, None), (-3, None), ("most", None),
                                       (True, None), (2.5, None),
                                       ("auto", 5), ("auto", "lots")])
def test_sample_size_refuses_bad_values(asked, cap):
    with pytest.raises(check_mutate.CheckError):
        check_mutate.sample_size(asked, 280, 12, cap)


def test_sample_size_refuses_a_design_with_no_points():
    with pytest.raises(check_mutate.CheckError):
        check_mutate.sample_size("auto", 0, 12, None)


def test_rtl_lines_skips_blanks_and_comments(tmp_path):
    f = tmp_path / "a.v"
    f.write_text("// head\n\nmodule a;\n  // note\n  wire x;\nendmodule\n",
                 encoding="utf-8")
    assert check_mutate.rtl_lines([f]) == 3


@pytest.mark.slow
def test_counter8_at_size_all_scores_every_point(tmp_path, capsys):
    ws = make_counter8_ws(tmp_path)
    src = ENGINE.parent / "corpus" / "vde" / "counter8" / "rtl"
    points = check_mutate.count_points(
        check_mutate.collect_sources(ws), "counter8", 1, tmp_path / "pts")
    code = check_mutate.main(["--workspace", str(ws), "--size", "all",
                              "--pdr-timeout", "60"])
    out = json.loads(capsys.readouterr().out)
    assert src.is_dir()
    assert out["size_rule"] == "all" and out["points"] == points, out
    assert out["total_mutants"] == points, out
    assert out["sampled_fraction"] == 1.0, out
    assert code in (0, 1), out        # 1: equivalent mutants are info rows
    assert not [v for v in out["violations"] if v["severity"] != "info"], out
    assert out["kill_rate"] == 1.0, out


# --- survivor causes (#82c) ---------------------------------------------
CAUSE_RTL = """\
module cause8 (
    input  wire       clk,
    input  wire       rst,
    input  wire       down,
    output reg  [7:0] count
);
  always @(posedge clk) begin
    if (rst)
      count <= 8'd0;
    else if (down)
      count <= count - 8'd1;
    else
      count <= count + 8'd1;
  end
endmodule
"""

# never sets `down` (line 11 never runs) and checks only count[0] (a
# change in count[7] is never seen)
CAUSE_TB = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge


@cocotb.test()
async def test_lsb_toggles(dut):
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    dut.down.value = 0
    dut.rst.value = 1
    for _ in range(2):
        await FallingEdge(dut.clk)
    dut.rst.value = 0
    prev = int(dut.count.value) & 1
    for _ in range(300):
        await FallingEdge(dut.clk)
        cur = int(dut.count.value) & 1
        assert cur == prev ^ 1, f"count[0] stuck at {cur}"
        prev = cur
"""


def make_cause_ws(tmp_path: Path) -> tuple[Path, Path, list[str]]:
    """rtl/, tb/, mcy's design.il and every `mutate -list` line for it."""
    import subprocess
    (tmp_path / "rtl").mkdir()
    (tmp_path / "tb").mkdir()
    rtl = tmp_path / "rtl" / "cause8.v"
    rtl.write_text(CAUSE_RTL, encoding="utf-8")
    (tmp_path / "tb" / "test_cause8.py").write_text(CAUSE_TB, encoding="utf-8")
    il, pts = tmp_path / "design.il", tmp_path / "pts.txt"
    subprocess.run([str(check_mutate.EDA_BIN), "yosys", "-q", "-p",
                    f"read_verilog -sv -nosynthesis {rtl}; hierarchy -top "
                    f"cause8; proc; {write_il()} {il}; mutate -list 1000 "
                    f"-seed 1 -o {pts}"], check=True)
    return rtl, il, pts.read_text(encoding="utf-8").splitlines()


@pytest.mark.slow
def test_survivor_causes_unreached_line_and_unchecked_output(tmp_path):
    rtl, il, pts = make_cause_ws(tmp_path)
    on_11 = next(p for p in pts if "-mode inv" in p and "$sub" in p
                 and "-port Y" in p)
    add_7 = next(p for p in pts if "-mode inv" in p and "$add" in p
                 and "-port Y -portbit 7" in p)
    causes, skipped = check_mutate.survivor_causes(
        [rtl], "cause8", tmp_path / "tb", 1, il,
        [{"id": 1, "mutation": on_11}, {"id": 2, "mutation": add_7}],
        ["count"], tmp_path / "causes", 2)
    assert skipped is None
    assert causes[1] == {"cause": "not_activated", "file": "cause8.v",
                         "line": 11}
    assert causes[2]["cause"] == "not_detected", causes[2]
    assert causes[2]["port"] == "count"
    assert causes[2]["t_ns"] > 0


def test_activation_takes_the_narrowest_counted_range(tmp_path):
    f = str(tmp_path / "a.v")
    hits = {str(Path(f).resolve()): {8: 5, 11: 0, 13: 7}}
    narrow = f"mutate -mode inv -src {f}:11.16-11.28 -src {f}:7.3-14.6"
    assert check_mutate.activation(narrow, hits) == (False, "a.v", 11)
    on_13 = f"mutate -mode inv -src {f}:13.16-13.28 -src {f}:7.3-14.6"
    assert check_mutate.activation(on_13, hits) == (True, "a.v", 13)
    # a port declaration carries no counted line: the block's range decides
    decl = f"mutate -mode inv -src {f}:5.23-5.28 -src {f}:7.3-14.6"
    assert check_mutate.activation(decl, hits) == (True, "a.v", 8)
    assert check_mutate.activation(f"mutate -src {f}:2.1-2.9", hits) is None
    assert check_mutate.activation("mutate -mode inv", hits) is None


def test_trace_compare_finds_the_first_differing_output(tmp_path):
    base = tmp_path / "base.txt"
    base.write_text("0 x 0\n10000 0 0\n10000 0 0\n20000 1 0\n30000 1 1\n",
                    encoding="utf-8")
    same = tmp_path / "same.txt"
    same.write_text("0 x 0\n10000 0 0\n15000 0 0\n20000 1 0\n30000 1 1\n",
                    encoding="utf-8")
    late = tmp_path / "late.txt"
    late.write_text("0 x 0\n10000 0 0\n20000 1 0\n30000 1 0\n",
                    encoding="utf-8")
    early = tmp_path / "early.txt"
    early.write_text("0 x 0\n10000 0 0\n12000 0 1\n", encoding="utf-8")
    rt = check_mutate.read_trace
    outs = ["a", "b"]
    assert rt(base) == [(0, ("x", "0")), (10000, ("0", "0")),
                        (20000, ("1", "0")), (30000, ("1", "1"))]
    assert check_mutate.first_divergence(rt(base), rt(same), outs) is None
    assert check_mutate.first_divergence(rt(base), rt(late), outs) == (
        30.0, "b")
    assert check_mutate.first_divergence(rt(base), rt(early), outs) == (
        12.0, "b")


def test_score_routes_each_survivor_by_its_cause():
    ms = [{"id": i, "mutation": f"m{i}", "class": "condition_inverted",
           "killed": False, "survived": True, "src": "a.v"}
          for i in (1, 2, 3, 4)]
    ms.append({"id": 5, "mutation": "m5", "class": "other", "killed": True,
               "survived": False, "src": "a.v"})
    causes = {1: {"cause": "not_activated", "file": "a.v", "line": 11},
              2: {"cause": "not_propagated"},
              3: {"cause": "not_detected", "port": "y", "t_ns": 42.0},
              4: {"cause": "unknown", "error": "probe timed out"}}
    _, vs = check_mutate.score(ms, set(), None, causes)
    by = {v["msg"].split()[1]: v for v in vs if v["kind"].startswith(
        "survivor_")}
    assert by["1"]["cause"] == "not_activated"
    assert "never run line 11 of a.v" in by["1"]["msg"]
    assert "never reaches an output port" in by["2"]["msg"]
    assert "output y differs" in by["3"]["msg"]
    assert "add a check on y" in by["3"]["msg"]
    assert "probe timed out" in by["4"]["msg"]
    assert all(v["severity"] == "error" for v in by.values())


# --- #526: a not_detected survivor fails the gate, whatever its class -----
def test_a_not_detected_survivor_of_any_class_is_an_error():
    ms = _nine_killed_plus(_mutant(11, "other", False),
                           _mutant(12, "stuck_other", False),
                           _mutant(13, "conditional_stuck", False),
                           _mutant(14, "condition_inverted", False))
    causes = {11: {"cause": "not_detected", "port": "y", "t_ns": 42.0},
              12: {"cause": "not_activated", "file": "a.v", "line": 3},
              13: {"cause": "not_propagated"},
              14: {"cause": "not_detected", "port": "z", "t_ns": 7.0}}
    _, vs = check_mutate.score(ms, set(), None, causes)
    by = {v["msg"].split()[1]: v for v in vs if v["kind"].startswith(
        "survivor_")}
    nd = by["11"]
    assert (nd["kind"], nd["severity"]) == ("survivor_not_detected", "error")
    assert (nd["cause"], nd["class"], nd["port"], nd["t_ns"]) == (
        "not_detected", "other", "y", 42.0)
    assert "add a check on y" in nd["msg"]
    # other causes keep their class's severity
    assert (by["12"]["kind"], by["12"]["severity"]) == (
        "survivor_stuck_other", "info")
    assert (by["13"]["kind"], by["13"]["severity"]) == (
        "survivor_conditional_stuck", "info")
    # a must-kill class keeps its own kind and gains the port and time
    mk = by["14"]
    assert (mk["kind"], mk["severity"]) == ("survivor_condition_inverted",
                                            "error")
    assert (mk["port"], mk["t_ns"]) == ("z", 7.0)


def _gate_with_causes(tmp_path, monkeypatch, capsys, mutant, causes):
    ws, _ = make_stubbed_run(tmp_path, monkeypatch,
                             _nine_killed_plus(mutant), None)
    monkeypatch.setattr(check_mutate, "survivor_causes",
                        lambda *a, **k: (causes, None))
    check_mutate.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    # the verdict gate.py gives this report (an error finding fails it)
    import gate
    verdict = gate.evaluate("mutate", {}, out)["status"]
    return verdict, out, {v["kind"]: v["severity"] for v in out["violations"]}


def test_the_gate_fails_on_an_unchecked_port_and_passes_once_it_is_killed(
        tmp_path, monkeypatch, capsys):
    """9/10 clears the kill-rate threshold, so only the cause decides."""
    nd = {11: {"cause": "not_detected", "port": "count", "t_ns": 2570.0}}
    code, out, sev = _gate_with_causes(tmp_path / "a", monkeypatch, capsys,
                                       _mutant(11, "other", False), nd)
    assert out["kill_rate"] >= check_mutate.KILL_RATE_MIN, out
    assert sev == {"survivor_not_detected": "error"}, out
    assert code == "fail", out
    # the same mutant, killed by a checker on that port: nothing to report
    code, out, sev = _gate_with_causes(tmp_path / "b", monkeypatch, capsys,
                                       _mutant(11, "other", True), {})
    assert sev == {} and code == "pass", out
    # a cause other than not_detected keeps the survivor at info
    np = {11: {"cause": "not_propagated"}}
    code, out, sev = _gate_with_causes(tmp_path / "c", monkeypatch, capsys,
                                       _mutant(11, "other", False), np)
    assert sev == {"survivor_other": "info"} and code == "pass", out


# checks every bit of count, so a change on count[7] fails it
CAUSE_TB_CHECKED = CAUSE_TB.replace(
    "prev = int(dut.count.value) & 1", "prev = int(dut.count.value)").replace(
    "cur = int(dut.count.value) & 1", "cur = int(dut.count.value)").replace(
    'assert cur == prev ^ 1, f"count[0] stuck at {cur}"',
    'assert cur == (prev + 1) % 256, f"count {cur} after {prev}"')


@pytest.mark.slow
def test_a_real_unchecked_port_fails_and_a_checker_kills_the_mutant(tmp_path):
    """The #526 case on real sims: count[7] held at 0 is a class the gate
    otherwise reports at info. The bench that checks only count[0] lets it
    live with the change visible on count, so it fails the gate as
    survivor_not_detected; a bench that checks all of count kills it."""
    rtl, il, pts = make_cause_ws(tmp_path)
    bit7 = next(p for p in pts if "-mode const0" in p and "$add" in p
                and "-port Y -portbit 7 " in p)
    cls = check_mutate.classify(bit7, {"count"})
    assert cls not in check_mutate.MUST_KILL_CLASSES, cls
    causes, _ = check_mutate.survivor_causes(
        [rtl], "cause8", tmp_path / "tb", 1, il,
        [{"id": 1, "mutation": bit7}], ["count"], tmp_path / "causes", 2)
    assert causes[1]["cause"] == "not_detected", causes
    assert causes[1]["port"] == "count"
    killed = [_mutant(i, "stuck_other", True) for i in range(2, 11)]
    m = {"id": 1, "mutation": bit7, "class": cls, "killed": False,
         "survived": True, "src": "cause8.v"}
    _, vs = check_mutate.score([m, *killed], set(), None, causes)
    assert [(v["kind"], v["severity"]) for v in vs] == [
        ("survivor_not_detected", "error")]
    # with a checker on count, the mutant's own sim fails a test: killed
    (tmp_path / "tb" / "test_cause8.py").write_text(CAUSE_TB_CHECKED,
                                                    encoding="utf-8")
    net = check_mutate.write_mutant_verilog(il, bit7, tmp_path / "chk")
    common = ["--tb", str((tmp_path / "tb").resolve()), "--top", "cause8",
              "--seed", "1", "--watch", "count", "--outputs", "count"]
    r = check_mutate.run_probe(["trace", *common, "--work",
                                str(tmp_path / "chk" / "trace"),
                                "--netlist", str(net)])
    assert r["ok"] and r["passed"] is False, r
    base = check_mutate.write_mutant_verilog(il, "", tmp_path / "base")
    r = check_mutate.run_probe(["trace", *common, "--work",
                                str(tmp_path / "base" / "trace"),
                                "--netlist", str(base)])
    assert r["ok"] and r["passed"] is True, r
    m.update(killed=True, survived=False)
    _, vs = check_mutate.score([m, *killed], set(), None, {})
    assert vs == []


# --- #82d: a mutant whose sim never ends is a timeout, not a kill ---------
# The tb waits for count to reach 9 with no bound of its own; a mutant that
# breaks the count never gets there, and the Clock keeps the sim running
# forever. Before #82d that held the whole gate until mcy run's own 600 s
# backstop and then refused it.
TB_WAITS_FOREVER = """\
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge

# req: REQ-WRAP
@cocotb.test()
async def test_reaches_nine(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    await FallingEdge(dut.clk)
    dut.rst.value = 1
    await FallingEdge(dut.clk)
    dut.rst.value = 0
    while int(dut.count.value) != 9:
        await FallingEdge(dut.clk)
    await FallingEdge(dut.clk)
    assert int(dut.count.value) == 10
"""


@pytest.mark.slow
def test_a_mutant_that_never_ends_is_a_timeout_not_a_kill(tmp_path, capsys,
                                                          monkeypatch):
    # a short limit keeps the test quick; the gate's own floor is 60 s
    monkeypatch.setattr(check_mutate, "SIM_LIMIT_FLOOR_S", 20.0)
    monkeypatch.setattr(check_mutate, "SIM_LIMIT_FACTOR", 5.0)
    ws = make_ws(tmp_path, TB_WAITS_FOREVER)
    code = check_mutate.main(["--workspace", str(ws), "--size", "8",
                              "--seed", "1"])
    out = json.loads(capsys.readouterr().out)
    assert code in (0, 1), out
    assert out["baseline_sim_s"] > 0 and out["sim_limit_s"] >= 20, out
    assert out["timeouts"] >= 1, out
    for mid in out["timeout_ids"]:
        assert out["killed_by"][str(mid)] is None, out
    assert out["killed"] + out["survived"] + out["timeouts"] \
        == out["scored_mutants"], out
    kinds = [v["kind"] for v in out["violations"]
             if v["kind"].startswith("timeout_")]
    assert len(kinds) == out["timeouts"], out


def test_sim_limit_and_run_backstop_follow_the_baseline():
    assert check_mutate.sim_limit(0.5) == check_mutate.SIM_LIMIT_FLOOR_S
    assert check_mutate.sim_limit(12.3) == 123.0
    # 24 mutants on 4 workers, every one hanging to 100 s: 6 rounds
    assert check_mutate.run_timeout_for(24, 4, 100.0) == \
        600.0 + check_mutate.RUN_TIMEOUT_S
    assert check_mutate.run_timeout_for(24, 64, 60.0) == \
        check_mutate.RUN_TIMEOUT_S + 60.0
    assert check_mutate.run_timeout_for(24, 4, None) == \
        check_mutate.RUN_TIMEOUT_S


def test_score_counts_a_timeout_as_not_killed():
    ms = [{"id": i, "mutation": f"m{i}", "class": "stuck_other",
           "killed": True, "survived": False, "src": "a.v"}
          for i in range(2, 10)]
    ms.append({"id": 10, "mutation": "m10", "class": "output_stuck",
               "killed": False, "survived": False, "timeout": True,
               "src": "a.v"})
    facts, violations = check_mutate.score(ms, set(), limit_s=60.0)
    assert facts["killed"] == 8 and facts["timeouts"] == 1
    assert facts["survived"] == 0 and facts["timeout_ids"] == [10]
    assert facts["kill_rate"] == round(8 / 9, 4)
    tv = [v for v in violations if v["kind"] == "timeout_output_stuck"]
    assert len(tv) == 1 and tv[0]["severity"] == "error"
    assert "60 s" in tv[0]["msg"]


def test_proofs_run_one_per_proof_mem_of_headroom():
    # abc pdr proofs grow to GBs each: the proof pool shrinks to the
    # memory there is, never below one, never above the jobs asked for
    mb = check_mutate.PROOF_MEM_MB
    assert check_mutate.proof_jobs(20, None) == 20
    assert check_mutate.proof_jobs(20, 3 * mb + 1) == 3
    assert check_mutate.proof_jobs(20, mb - 1) == 1
    assert check_mutate.proof_jobs(2, 100 * mb) == 2
    room = check_mutate.memory_headroom_mb()
    assert room is None or isinstance(room, int)
