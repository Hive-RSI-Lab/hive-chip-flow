"""check_env.py's tested versions, and gate.py's refusal of any other.

A toolchain chip-flow was never tested with launches cleanly and can still
pass a bad design (#560) or move extracted parasitics (#635), so a tool at a
version outside check_env.TESTED_VERSIONS is a failed row in `eda check-env`
and an exit 2 from every gate. The planted toolchains here are a bin/eda that
answers the version questions the way the real tools do, with one version
changed; the slow test asks the real toolchain."""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))
sys.path.insert(0, str(REPO / "tests"))

import check_env  # noqa: E402
import gate  # noqa: E402
from checklib import CheckError  # noqa: E402
from test_gate import make_checks_dir, make_gates_yaml, make_ws  # noqa: E402

PDK = check_env.TESTED_VERSIONS["pdk-gf180mcuD"][0]
# what each tool prints on IIC-OSIC-TOOLS 2026.09
BANNERS = {
    "yosys": "Yosys 0.69 (git sha1 0000000, clang++ 18.1.3)",
    "sby": "SBY v0.69-dirty",
    "eqy": "EQY v0.69-dirty",
    "kepler-formal": "kepler version 1\nnaja git hash: 1d33c24c",
    "verilator": "Verilator 5.052 2026-09-01 rev v5.052",
    "iverilog": "Icarus Verilog version 14.0 (devel) "
                "(s20260301-477-gd1982fc7-dirty) ()",
    "vvp": "Icarus Verilog runtime version 14.0 (devel) "
           "(s20260301-477-gd1982fc7-dirty) ()",
    "ngspice": "** ngspice-47 : Circuit level simulation program",
    "openroad": "26Q3-2443-g50432012f",
    "sta": "3.1.0",
    "env-openroad": "26Q1-1024-gdcf36133a ",
    "env-sta": "2.7.0",
    "env-yices-smt2": "Yices 2.7.0\nCopyright SRI International.",
    "slang": "slang version 11.0.497+31a29606",
    "nextpnr-ice40": '"nextpnr-ice40" -- Next Generation Place and Route '
                     "(Version nextpnr-0.11.1-31-g3edea68e)",
    "FasterCap": "Running FasterCap version 6.0.7\nCopyright 2019",
    "cvc_rv": "CVC: Circuit Validation Check  Version 1.1.7",
    "kpex": "kpex 0.4.4",
    "klayout": "KLayout 0.30.12",
    "netgen": "Netgen 1.5.323 compiled on Tue Sep  1",
    "magic": "Magic 8.3 revision 684\nVersion 8.3 revision 684. Compiled on x",
    "librelane": "3.1.0.dev3",
    "cocotb": "2.1.0",
    "cocotbext.ams": "0.1.0",
}
STUB = r"""#!/bin/sh
echo "$*" >> "$STUB_DIR/calls"
name="$1"
case "$1" in
  --print-toolchain-root) echo "$STUB_DIR/tree"; exit 0 ;;
  python3)
    case "$3" in
      *__version__*) name="${3#import }"; name="${name%%;*}" ;;
      *klayout-pex*) name=kpex ;;
      *) echo "Mutation Cover"; exit 0 ;;
    esac ;;
  env) name="env-$2" ;;
  cvc_rv) echo > default.cvcrc ;;
esac
[ -f "$STUB_DIR/$name" ] || { echo "$name: not found" >&2; exit 1; }
exec cat "$STUB_DIR/$name"
"""


@pytest.fixture
def toolchain(tmp_path, monkeypatch):
    """A planted toolchain: toolchain(magic="...") changes what a tool
    prints, None takes the tool away, pdk="..." changes the PDK commit."""
    def make(pdk=PDK, **banners):
        stub = tmp_path / "stub"
        tree = stub / "tree"
        current = tree / check_env.PDK_CURRENT_REL
        current.parent.mkdir(parents=True)
        current.write_text(pdk + "\n")
        commit = tree / check_env.PDK_VERSIONS_REL / pdk / "gf180mcuD"
        commit.mkdir(parents=True)
        (tree / check_env.PDK_LINK_REL).symlink_to(commit)
        (tree / check_env.MCY_REL).parent.mkdir(parents=True)
        (tree / check_env.MCY_REL).write_text("")
        for name, text in {**BANNERS, **banners}.items():
            if text is not None:
                (stub / name).write_text(text + "\n")
        eda = stub / "eda"
        eda.write_text(STUB)
        eda.chmod(0o755)
        monkeypatch.setenv("STUB_DIR", str(stub))
        monkeypatch.delenv("PDK_ROOT", raising=False)
        monkeypatch.setattr(check_env, "EDA_BIN", eda)
        # a memory of its own: the real toolchain's pass, which other tests in
        # this process lean on, stays remembered
        monkeypatch.setattr(check_env, "_require_tested_tools", lru_cache(
            check_env._require_tested_tools.__wrapped__))
        return stub
    return make


def rows_of(payload: dict) -> dict:
    return {r["tool"]: r for r in payload["tools"]}


def run_lint_gate(tmp_path: Path, ws: Path) -> int:
    return gate.main(["--gate", "lint", "--workspace", str(ws),
                      "--gates", str(make_gates_yaml(tmp_path)),
                      "--checks-dir", str(make_checks_dir(tmp_path))])


def test_every_tool_check_env_reads_a_version_of_is_held_to_a_list():
    asked = {*check_env.CLI_TOOLS, "magic", *check_env.PY_VERSION_TOOLS,
             "pdk-gf180mcuD"}
    assert asked == set(check_env.TESTED_VERSIONS)
    assert all(check_env.TESTED_VERSIONS.values())


def test_ams_versions_are_cosimlibs():
    # read, not imported: cosimlib needs the simulator's own packages
    tree = ast.parse((REPO / "engine/lib/cosimlib.py").read_text())
    found = [ast.literal_eval(n.value) for n in tree.body
             if isinstance(n, ast.Assign)
             and n.targets[0].id == "TESTED_AMS_VERSIONS"]
    assert found == [check_env.TESTED_VERSIONS["cocotbext-ams"]]


def test_tested_toolchain_passes(toolchain):
    toolchain()
    payload = check_env.build_report(None, 30)
    assert payload["status"] == "pass", payload["failing"]
    check_env.require_tested_tools()


@pytest.mark.parametrize("tool, change, says", [
    ("magic", {"magic": "Version 8.3 revision 706. Compiled on x"},
     ["8.3 revision 706.", "8.3 revision 684.", "8.3 revision 685."]),
    # an older version is as untested as a newer one
    ("magic", {"magic": "Version 8.3 revision 68. Compiled on x"},
     ["8.3 revision 68. ", "8.3 revision 684."]),
    ("yosys", {"yosys": "Yosys 0.71 (git sha1 0)"}, ["0.71", "0.69", "0.70"]),
    ("yosys", {"yosys": "Yosys 0.69+12 (git sha1 0)"}, ["0.69+12"]),
    # every development build of Icarus says 14.0: the snapshot tells them apart
    ("iverilog", {"iverilog": "Icarus Verilog version 14.0 (devel) "
                              "(s20260301-1280-g587c0339-dirty)"},
     ["1280-g587c0339", "477-gd1982fc7", "579-g15d870a5"]),
    # LibreLane's own builds, apart from the ones `eda openroad|sta` start
    ("openroad-librelane", {"env-openroad": "26Q4"}, ["26Q4", "26Q1-1024"]),
    ("sta-librelane", {"env-sta": "3.1.0"}, ["3.1.0", "2.7.0"]),
    ("kpex", {"kpex": "kpex 0.11.1"}, ["0.11.1", "0.4.4", "0.6.8"]),
    ("FasterCap", {"FasterCap": "Running FasterCap version 6.4.0"},
     ["6.4.0", "6.0.7"]),
    ("librelane", {"librelane": "3.1.0.dev6"}, ["dev6", "3.1.0.dev3"]),
    ("pdk-gf180mcuD", {"pdk": "0" * 40}, ["0" * 40, PDK]),
])
def test_an_untested_version_fails_its_row_and_every_gate(
        toolchain, tool, change, says):
    toolchain(**change)
    payload = check_env.build_report(None, 30)
    assert payload["status"] == "fail"
    assert payload["failing"] == [tool]
    row = rows_of(payload)[tool]
    assert row["untested"] is True
    assert "not a version chip-flow was tested with" in row["detail"]
    with pytest.raises(CheckError) as exc:
        check_env.require_tested_tools()
    for text in says:
        assert text in row["detail"]
        assert text in str(exc.value)


def test_the_pdk_link_must_lead_to_the_named_commit(toolchain):
    link = toolchain() / "tree" / check_env.PDK_LINK_REL
    link.unlink()
    link.mkdir()
    payload = check_env.build_report(None, 30)
    assert payload["failing"] == ["pdk-gf180mcuD"]
    assert "not to the ciel commit" in rows_of(payload)["pdk-gf180mcuD"]["detail"]


def test_another_pdk_root_is_refused(toolchain, tmp_path, monkeypatch):
    """bin/eda hands a set PDK_ROOT to magic, netgen and LibreLane."""
    stub = toolchain()
    monkeypatch.setenv("PDK_ROOT", str(stub / "tree" / "foss" / "pdks"))
    check_env.require_tested_tools()
    monkeypatch.setenv("PDK_ROOT", str(tmp_path))
    with pytest.raises(CheckError, match="unset PDK_ROOT"):
        check_env.require_tested_tools()


def test_asking_leaves_no_file_where_it_runs(toolchain, tmp_path, monkeypatch):
    toolchain()
    here = tmp_path / "here"
    here.mkdir()
    monkeypatch.chdir(here)
    check_env.require_tested_tools()
    assert list(here.iterdir()) == []


def test_check_env_exits_1_on_an_untested_version(toolchain, capsys):
    toolchain(magic="Version 8.3 revision 706. x")
    assert check_env.main([]) == 1
    assert json.loads(capsys.readouterr().out)["failing"] == ["magic"]


def test_gate_refuses_an_untested_magic(toolchain, tmp_path, capsys):
    """Exit 2, the tested versions named, and the workspace as it was: an
    earlier pass is neither marked stale nor replaced."""
    ws = make_ws(tmp_path)
    toolchain()
    assert run_lint_gate(tmp_path, ws) == 0
    capsys.readouterr()
    before = (ws / "state.json").read_text()
    (tmp_path / "stub" / "magic").write_text("Version 8.3 revision 706. x\n")
    check_env._require_tested_tools.cache_clear()
    assert run_lint_gate(tmp_path, ws) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "error"
    for text in ("revision 706.", "revision 684.", "revision 685.",
                 "TESTED_VERSIONS"):
        assert text in out["remediation"]
    assert (ws / "state.json").read_text() == before


def test_a_tool_that_does_not_answer_is_refused_and_asked_again(toolchain):
    stub = toolchain(netgen=None)
    with pytest.raises(CheckError, match="netgen: netgen: not found"):
        check_env.require_tested_tools()
    (stub / "netgen").write_text(BANNERS["netgen"] + "\n")
    check_env.require_tested_tools()


def test_a_pass_is_asked_for_once(toolchain):
    stub = toolchain()
    check_env.require_tested_tools()
    calls = (stub / "calls").read_text()
    check_env.require_tested_tools()
    assert (stub / "calls").read_text() == calls


def test_faults_and_bench_are_held_to_it_too(toolchain, tmp_path):
    # both call run_report_for_gate themselves, never gate.main
    toolchain(yosys="Yosys 0.71 (git sha1 0)")
    with pytest.raises(CheckError, match="Yosys 0.71"):
        gate.run_report_for_gate({"tool": "fakegate"}, tmp_path,
                                 make_checks_dir(tmp_path))


@pytest.mark.slow
def test_the_pinned_toolchain_is_tested():
    env = {k: v for k, v in os.environ.items() if k != "STUB_DIR"}
    proc = subprocess.run([str(REPO / "bin" / "eda"), "check-env",
                           "--timeout", "300"], env=env, capture_output=True,
                          text=True, timeout=900)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-1000:]
