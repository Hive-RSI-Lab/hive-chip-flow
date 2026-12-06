"""A bench that ignores the tile's pad reset latency fails by name: sim says
tb_ignores_pad_latency and holdout says holdout_ignores_pad_latency when a
test fails through the frame, passes driving the block directly, and the
bench never reads the latency (cocotblib.reads_pad_reset_latency). A real RTL
bug fails both runs and stays a plain failed test. The real-sim cases plant
a hand-driven reset in corpus/vde/counter8's own benches and run REAL
cocotb-on-Icarus, so they are `slow` (tests/check-slow.sh), off the
engine suite's CPU budget (#668)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))

import cluster_violations  # noqa: E402
import cocotblib  # noqa: E402
import faults  # noqa: E402
import gate as gate_mod  # noqa: E402

RUNG = REPO / "corpus" / "vde" / "counter8"
IMPORT = "from padreset import pad_reset\n"
# what a bench written for a bare block does: release reset and carry on,
# as if the block left reset on that edge
BY_HAND = '''
async def pad_reset(dut, rst, cycles):
    rst.value = 1
    for _ in range(cycles):
        await FallingEdge(dut.clk)
    rst.value = 0
'''


def write(d: Path, **modules: str) -> list[Path]:
    for name, text in modules.items():
        (d / f"{name}.py").write_text(text, encoding="utf-8")
    return [d]


@pytest.mark.parametrize("text", [
    "import padreset\n",
    "from padreset import pad_reset\n",
    "def f(dut):\n    return dut.tt_pad_reset_latency.value\n",
    "NET = 'tt_pad_reset_latency'\n",
])
def test_a_bench_that_reads_the_latency_is_seen(tmp_path, text):
    dirs = write(tmp_path, test_x=text)
    assert cocotblib.reads_pad_reset_latency(["test_x"], dirs)


def test_a_helper_module_the_bench_imports_counts(tmp_path):
    dirs = write(tmp_path, test_x="from common import reset\n",
                 common="from deeper import reset\n",
                 deeper="from padreset import pad_reset as reset\n")
    assert cocotblib.reads_pad_reset_latency(["test_x"], dirs)


@pytest.mark.parametrize("text", [
    "import cocotb\n",
    "# from padreset import pad_reset, tt_pad_reset_latency\nimport cocotb\n",
    "from common import reset\n",  # not on the search path: nothing to read
    "def broken(:\n",
])
def test_a_bench_that_does_not_read_it_is_seen(tmp_path, text):
    dirs = write(tmp_path, test_x=text)
    assert not cocotblib.reads_pad_reset_latency(["test_x"], dirs)


def test_a_helper_import_cycle_ends(tmp_path):
    dirs = write(tmp_path, test_x="import a\n", a="import b\n", b="import a\n")
    assert not cocotblib.reads_pad_reset_latency(["test_x"], dirs)


HAND = """
async def by_hand(dut):
    dut.rst.value = 1
"""


@pytest.mark.parametrize("text", [
    # straight from the test
    "from padreset import pad_reset\nasync def test_t(dut):\n"
    "    await pad_reset(dut, dut.rst, 3)\n",
    "import padreset as pr\nasync def test_t(dut):\n"
    "    await pr.pad_reset(dut, dut.rst, 3)\n",
    "async def test_t(dut):\n    n = dut.tt_pad_reset_latency.value\n",
    "async def test_t(dut):\n    n = getattr(dut, 'tt_pad_reset_latency')\n",
    "from ttlib import PAD_RESET_LATENCY_NET as N\n"
    "async def test_t(dut):\n    n = getattr(dut, N)\n",
    # through a helper, a class, a global set from the net
    "from padreset import pad_reset\nasync def _r(dut):\n"
    "    await pad_reset(dut, dut.rst, 3)\nasync def _go(dut):\n"
    "    await _r(dut)\nasync def test_t(dut):\n    await _go(dut)\n",
    "from padreset import pad_reset\nclass Env:\n"
    "    async def reset(self, dut):\n        await pad_reset(dut, dut.rst, 3)\n"
    "async def test_t(dut):\n    await Env().reset(dut)\n",
    "NET = 'tt_pad_reset_latency'\nasync def test_t(dut):\n"
    "    n = getattr(dut, NET)\n",
    # passed, not called
    "import cocotb\nfrom padreset import pad_reset\nasync def test_t(dut):\n"
    "    cocotb.start_soon(pad_reset(dut, dut.rst, 3))\n",
])
def test_a_test_that_reads_the_latency_is_seen(tmp_path, text):
    dirs = write(tmp_path, test_x=text)
    assert cocotblib.tests_reading_pad_reset_latency(
        {"test_t"}, ["test_x"], dirs) == {"test_t"}


@pytest.mark.parametrize("helper", [
    "from padreset import pad_reset as reset\n",
    "import padreset\nasync def reset(dut):\n"
    "    await padreset.pad_reset(dut, dut.rst, 3)\n",
    "from deeper import reset\n",
])
def test_a_helper_module_the_test_uses_counts(tmp_path, helper):
    dirs = write(tmp_path, test_x="import common\nfrom common import reset\n"
                 "async def test_t(dut):\n    await reset(dut)\n"
                 "async def test_u(dut):\n    await common.reset(dut)\n"
                 "async def test_v(dut):\n    pass\n",
                 common=helper,
                 deeper="from padreset import pad_reset as reset\n")
    assert cocotblib.tests_reading_pad_reset_latency(
        {"test_t", "test_u", "test_v"}, ["test_x"], dirs) == {"test_t",
                                                               "test_u"}


def test_a_hand_reset_test_beside_a_pad_reset_one_is_judged_alone(tmp_path):
    """#521: importing padreset no longer vouches for every test"""
    dirs = write(tmp_path, test_x="from padreset import pad_reset\n" + HAND
                 + "async def test_pad(dut):\n"
                   "    await pad_reset(dut, dut.rst, 3)\n"
                   "async def test_hand(dut):\n    await by_hand(dut)\n")
    assert cocotblib.tests_reading_pad_reset_latency(
        {"test_pad", "test_hand"}, ["test_x"], dirs) == {"test_pad"}
    # the old whole-bench reading still vouches for both
    assert cocotblib.reads_pad_reset_latency(["test_x"], dirs)


def test_a_test_found_in_no_module_is_judged_by_its_bench(tmp_path):
    reading = write(tmp_path, test_x="from padreset import pad_reset\n")
    assert cocotblib.tests_reading_pad_reset_latency(
        {"made_by_a_factory"}, ["test_x"], reading) == {"made_by_a_factory"}
    other = tmp_path / "other"
    other.mkdir()
    blind = write(other, test_x="import cocotb\n")
    assert not cocotblib.tests_reading_pad_reset_latency(
        {"made_by_a_factory"}, ["test_x"], blind)


def test_a_helper_cycle_ends(tmp_path):
    dirs = write(tmp_path, test_x="async def a(dut):\n    await b(dut)\n"
                 "async def b(dut):\n    await a(dut)\n"
                 "async def test_t(dut):\n    await a(dut)\n",
                 )
    assert not cocotblib.tests_reading_pad_reset_latency(
        {"test_t"}, ["test_x"], dirs)
    dirs = write(tmp_path, test_x="import a\nasync def test_t(dut):\n"
                 "    await a.go(dut)\n",
                 a="import b\nasync def go(dut):\n    await b.go(dut)\n",
                 b="import a\nasync def go(dut):\n    await a.go(dut)\n")
    assert not cocotblib.tests_reading_pad_reset_latency(
        {"test_t"}, ["test_x"], dirs)


def test_both_kinds_route_to_the_writer_of_that_bench():
    assert cluster_violations.fixer_for("tb_ignores_pad_latency") == "testbench"
    assert cluster_violations.fixer_for(
        "holdout_ignores_pad_latency") == "holdout_stimulus"


def hand_reset_workspace(tmp_path: Path) -> Path:
    ws = faults.make_scratch_workspace(tmp_path, RUNG, "vde", "counter8")
    for bench in (ws / "tb" / "test_counter8.py",
                  ws / "holdout" / "test_counter8_holdout.py"):
        text = bench.read_text(encoding="utf-8")
        assert IMPORT in text, bench
        bench.write_text(text.replace(IMPORT, BY_HAND), encoding="utf-8")
    return ws


def run(ws: Path, name: str) -> dict:
    row = gate_mod.load_gates(gate_mod.DEFAULT_GATES)["vde"][name]
    return gate_mod.evaluate(name, row, gate_mod.run_report_for_gate(row, ws))


def kinds(result: dict) -> set:
    return {v.get("kind") for v in result.get("failing") or []}


@pytest.mark.slow
def test_a_tb_that_ignores_the_latency_fails_by_name(tmp_path):
    result = run(hand_reset_workspace(tmp_path), "sim")
    assert result["status"] == "fail"
    assert "tb_ignores_pad_latency" in kinds(result), result["failing"]
    named = [v for v in result["failing"]
             if v["kind"] == "tb_ignores_pad_latency"]
    assert all("padreset.pad_reset" in v["msg"] for v in named)


@pytest.mark.slow
def test_a_holdout_that_ignores_the_latency_fails_by_name(tmp_path):
    result = run(hand_reset_workspace(tmp_path), "holdout")
    assert result["status"] == "fail"
    assert kinds(result) == {"holdout_ignores_pad_latency"}, result["failing"]
    for v in result["failing"]:
        assert v["msg"].startswith("a held-out test for requirement(s) REQ-")
        assert "test_" not in v["msg"]  # the fixer never sees a test name


def one_hand_reset_workspace(tmp_path: Path) -> Path:
    """counter8's tb still imports padreset and resets through it in one
    test; the other test resets by hand"""
    ws = faults.make_scratch_workspace(tmp_path, RUNG, "vde", "counter8")
    bench = ws / "tb" / "test_counter8.py"
    text = bench.read_text(encoding="utf-8")
    hand = BY_HAND.replace("async def pad_reset", "async def _by_hand")
    old = "    await _reset(dut, cycles=4)\n"
    assert IMPORT in text and old in text
    text = text.replace(IMPORT, IMPORT + hand).replace(
        old, "    await FallingEdge(dut.clk)\n"
             "    await _by_hand(dut, dut.rst, 4)\n")
    bench.write_text(text, encoding="utf-8")
    return ws


@pytest.mark.slow
def test_only_the_test_that_resets_by_hand_is_named(tmp_path):
    """#521: a bench importing padreset used to vouch for every test in it,
    so a hand-reset test beside it failed as a plain failed test"""
    result = run(one_hand_reset_workspace(tmp_path), "sim")
    assert result["status"] == "fail"
    named = [v for v in result["failing"]
             if v["kind"] == "tb_ignores_pad_latency"]
    assert kinds(result) == {"tb_ignores_pad_latency"}, result["failing"]
    assert len(named) == 1, named
    assert "test_reset_held_at_start_clears_count" in str(named[0])
    assert "test_wraps_from_255_to_0" not in str(result["failing"])


@pytest.mark.slow
def test_a_real_rtl_bug_under_such_a_bench_stays_a_failed_test(tmp_path):
    """the count is wrong through the pad and driving the block directly"""
    ws = hand_reset_workspace(tmp_path)
    rtl = ws / "rtl" / "counter8.v"
    good = "count <= count + 8'd1;"
    text = rtl.read_text(encoding="utf-8")
    assert good in text
    rtl.write_text(text.replace(good, "count <= count + 8'd2;"),
                   encoding="utf-8")
    result = run(ws, "sim")
    assert result["status"] == "fail"
    assert kinds(result) == {"test_failed"}, result["failing"]
