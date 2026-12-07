"""RTLIL the gates parse as text across yosys versions: checklib.write_rtlil()
picks `write_rtlil -readable` where yosys takes it (0.71's default writes
twine ids, `$priv@N  # $old`), and the parsers in leclib, check_mutate and
check_formal accept a trailing `  # comment` and 0.71's `module $pub@N  #
\\top` head."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))
sys.path.insert(0, str(REPO / "tests"))

import check_formal  # noqa: E402
import check_mutate  # noqa: E402
import checklib  # noqa: E402
import leclib  # noqa: E402
from test_check_formal import PFD_CUTS, pfd_il  # noqa: E402
from test_check_lec import RTLIL  # noqa: E402


def _comment(text: str) -> str:
    """text with a twine-style comment on every cell, connect and wire line."""
    out = []
    for ln in text.split("\n"):
        word = ln.split()[0] if ln.split() else ""
        out.append(f"{ln}  # {ln.split()[-1]}" if word in
                   ("cell", "connect", "wire") else ln)
    return "\n".join(out)


@pytest.fixture
def fake_yosys(monkeypatch):
    """subprocess.run as a yosys that does (True) or does not (False) take
    -readable: the old one prints a syntax error and writes nothing."""
    calls = []

    def install(takes_readable: bool):
        def run(cmd, cwd=None, **kw):
            calls.append(cmd)
            if takes_readable:
                (Path(cwd) / "probe.il").write_text("module \\x\nend\n")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        monkeypatch.setattr(checklib.subprocess, "run", run)
        monkeypatch.setattr(checklib, "_RTLIL_WRITE", {})
        return calls
    return install


def test_write_rtlil_is_readable_where_yosys_takes_it(fake_yosys, monkeypatch):
    calls = fake_yosys(True)
    monkeypatch.setenv("EDA_TOOLCHAIN", "/tc/new")
    assert checklib.write_rtlil() == "write_rtlil -readable"
    assert checklib.write_rtlil() == "write_rtlil -readable"
    assert len(calls) == 1, "probed once per toolchain"


def test_write_rtlil_is_plain_when_the_probe_writes_nothing(fake_yosys,
                                                            monkeypatch):
    # a zero exit is not enough: 0.69's `yosys -p` syntax error can exit 0
    calls = fake_yosys(False)
    monkeypatch.setenv("EDA_TOOLCHAIN", "/tc/old")
    assert checklib.write_rtlil() == "write_rtlil"
    monkeypatch.setenv("EDA_TOOLCHAIN", "/tc/other")
    checklib.write_rtlil()
    assert len(calls) == 2, "a different toolchain is probed again"


def test_write_rtlil_is_plain_when_the_probe_cannot_run(monkeypatch):
    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr(checklib.subprocess, "run", run)
    monkeypatch.setattr(checklib, "_RTLIL_WRITE", {})
    assert checklib.write_rtlil() == "write_rtlil"


@pytest.mark.slow
def test_write_rtlil_writes_plain_names_on_this_toolchain(tmp_path):
    (tmp_path / "t.v").write_text(
        "module top(input clk, input a, output reg q);\n"
        "  always @(posedge clk) q <= ~a;\nendmodule\n")
    il = tmp_path / "t.il"
    subprocess.run([str(REPO / "bin" / "eda"), "yosys", "-q", "-p",
                    f"read_verilog {tmp_path / 't.v'}; proc; "
                    f"{checklib.write_rtlil()} {il}"],
                   check=True, capture_output=True)
    text = il.read_text(encoding="utf-8")
    assert "module \\top" in text.splitlines()
    assert "$priv@" not in text and "$pub@" not in text
    assert "connect \\Q \\q" in text


def test_rtlil_uncomment_leaves_strings_alone():
    assert checklib.rtlil_uncomment("  cell $dff $priv@3  # $d") == \
        "  cell $dff $priv@3"
    assert checklib.rtlil_uncomment("  connect \\Q \\q") == "  connect \\Q \\q"
    src = '  attribute \\src "a  # b"'
    assert checklib.rtlil_uncomment(src) == src


def test_lec_view_parses_a_commented_twine_head():
    plain = leclib.parse_view(RTLIL, "t", "net")
    twine = _comment(RTLIL).replace("module \\t\n",
                                    "module $pub@7  # \\t\n", 1)
    view = leclib.parse_view(twine, "t", "net")
    assert set(view.key_points) == set(plain.key_points) == {"m"}
    assert view.key_points["m"].pins == plain.key_points["m"].pins
    assert view.outputs == plain.outputs
    with pytest.raises(leclib.LecError):
        leclib.parse_view(twine.replace("# \\t\n", "# \\u\n", 1), "t", "net")


@pytest.mark.parametrize("head", ["module \\top", "module $pub@12  # \\top"])
def test_mutate_design_top_reads_either_head(tmp_path, head):
    il = tmp_path / "design.il"
    il.write_text(f"attribute \\top 1\n{head}\nend\n", encoding="utf-8")
    assert check_mutate.design_top(il) == "top"


def test_formal_clocking_reads_commented_cells():
    log = ("noise\n" + check_formal.CLOCK_MARK + "\n"
           + _comment("  cell $dff $a\n    parameter \\CLK_POLARITY 1'0\n"
                      "    connect \\CLK \\clk\n  end\n"))
    assert check_formal.clocking(log) == {
        "clocks": ["\\clk"], "negedge": ["$a"], "async": []}


def test_formal_cut_finds_flops_in_commented_rtlil():
    _, ctypes = check_formal.cut_async_reset_nets(_comment(pfd_il()),
                                                  PFD_CUTS)
    assert ctypes == {"dut.up": "$adff", "dut.dn": "$adff"}
