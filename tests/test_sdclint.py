"""engine/lib/sdclint.py and check_harden's read of the design SDC before
LibreLane (#554). The unit tests here feed sdclint text; the `slow` ones
run yosys and OpenSTA on a real two-clock block and on the PLL's own
constraints.sdc."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))

import check_harden  # noqa: E402
import sdclint  # noqa: E402
import speclib  # noqa: E402
import ttlib  # noqa: E402
from test_check_harden import (  # noqa: E402
    TWO_CLOCK_RTL, TWO_CLOCK_SPEC, _fake_run_factory, make_ws)

TWO_CLOCK_SDC = (
    "create_clock -name aux -period 25 [get_ports {ui_in[3]}]\n"
    "set_clock_groups -asynchronous -group [get_clocks clk] "
    "-group [get_clocks aux]\n")


# --- units ---------------------------------------------------------------

@pytest.mark.parametrize("line", [
    "set_cmd_units -time ps",
    "set_units -time ps -capacitance pF",
    "set_cmd_units -capacitance pF \\\n    -time {1ps}",
    "set_cmd_units -time 10ns",
])
def test_a_time_unit_other_than_ns_is_a_finding(line):
    found = sdclint.units_findings("# head\n" + line + "\n")
    assert len(found) == 1, found
    assert found[0]["line"] == 2
    assert "ns" in found[0]["msg"]


@pytest.mark.parametrize("text", [
    "set_cmd_units -time ns\n",
    "set_units -time 1ns\n",
    "set_cmd_units -capacitance pF\n",
    "# set_cmd_units -time ps\n",
    "create_clock -name aux -period 25 [get_ports {ui_in[3]}]\n",
])
def test_ns_or_no_time_unit_is_clean(text):
    assert sdclint.units_findings(text) == []


# --- OpenSTA output ------------------------------------------------------

LOG = f"""\
OpenSTA 3.1.0
Warning 1: some liberty note before the read
{sdclint.BEGIN}
[INFO] Using clock clk...
Warning 366: constraints.sdc line 49, port 'no_such_port' not found.
Error: base.sdc line 3, unknown option -bogus.
{sdclint.READ_ERROR} constraints.sdc: no net matches any of {{x}}
{sdclint.END}
{sdclint.NO_PATH} set_false_path line=50
{sdclint.EMPTY} set_max_delay line=51
"""


def test_parse_reads_warnings_errors_and_exceptions_between_the_markers():
    found, complete = sdclint.parse_sta(LOG)
    assert complete
    what = [(f["what"], f["file"], f["line"]) for f in found]
    assert what == [("warning", "constraints.sdc", 49),
                    ("error", "base.sdc", 3),
                    ("read_error", None, None),
                    ("no_path", "constraints.sdc", 50),
                    ("empty", "constraints.sdc", 51)]
    # the warning before read_sdc (a liberty read) is not the SDC's
    assert not any("liberty note" in f["msg"] for f in found)
    assert "no_such_port" in found[0]["msg"]
    assert "matches no timing path" in found[3]["msg"]


def test_a_clean_read_has_no_findings():
    log = f"{sdclint.BEGIN}\n[INFO] Using clock clk\n{sdclint.END}\n"
    assert sdclint.parse_sta(log) == ([], True)


def test_a_read_sta_never_finished_is_not_complete():
    found, complete = sdclint.parse_sta(f"{sdclint.BEGIN}\nSegmentation\n")
    assert (found, complete) == ([], False)


# --- check_harden, faked tools -------------------------------------------

def test_the_lint_synthesis_keeps_macro_instances(tmp_path):
    """LibreLane keeps a macro whose outputs nothing reads; the lint's
    yosys run must too, or an SDC naming the macro's pin reads as a
    missing pin. `=*` reaches the blackbox modules `*` skips."""
    ws = tmp_path
    (ws / "rtl").mkdir()
    rtl = ws / "rtl" / "top.v"
    rtl.write_text("module top; endmodule\n")
    tcl = sdclint.synth_tcl(ws, "top", [rtl], Path("cells.lib"),
                            [Path("macro.v")], tmp_path / "top.v", None)
    lines = tcl.splitlines()
    keep = lines.index("setattr -mod -set keep 1 =*")
    assert lines.index("read_verilog -lib macro.v") < keep
    assert keep < lines.index("hierarchy -top top")
    assert "setattr" not in sdclint.synth_tcl(
        ws, "top", [rtl], Path("cells.lib"), [], tmp_path / "top.v", None)


def test_a_lint_finding_is_refused_before_librelane(tmp_path, monkeypatch,
                                                    capsys):
    ws = make_ws(tmp_path)
    (ws / "harden").mkdir()
    (ws / "harden" / "constraints.sdc").write_text(
        "set_false_path -from [get_ports {ui_in[0]}]\n", encoding="utf-8")
    seen = []
    monkeypatch.setattr(check_harden, "SDC_LINT", lambda *a: seen.append(a)
                        or [{"what": "no_path", "file": "constraints.sdc",
                             "line": 1, "msg": "line 1: no path"}])

    def librelane(cwd):
        raise AssertionError("LibreLane ran on an SDC the lint refused")
    monkeypatch.setattr(check_harden.subprocess, "run",
                        _fake_run_factory(librelane))
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert [v["kind"] for v in out["violations"]] == ["sdc_lint"]
    assert out["violations"][0]["file"] == "harden/constraints.sdc"
    assert seen and not (ws / "harden" / "runs").exists()


def test_no_design_sdc_means_no_lint(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    monkeypatch.setattr(check_harden, "SDC_LINT", lambda *a: pytest.fail(
        "linted a design with no constraints.sdc"))

    def librelane(cwd):
        return subprocess.CompletedProcess(["eda"], 127, stdout="",
                                           stderr="not found")
    monkeypatch.setattr(check_harden.subprocess, "run",
                        _fake_run_factory(librelane))
    assert check_harden.main(["--workspace", str(ws)]) == 2


# --- real tools ----------------------------------------------------------

def _two_clock_ws(tmp_path, sdc: str) -> Path:
    ws = tmp_path / "ws"
    for sub in ("rtl", "spec", "harden"):
        (ws / sub).mkdir(parents=True)
    (ws / "rtl" / "twoclk.v").write_text(TWO_CLOCK_RTL, encoding="utf-8")
    (ws / "spec" / "spec.yaml").write_text(TWO_CLOCK_SPEC, encoding="utf-8")
    (ws / "harden" / "constraints.sdc").write_text(sdc, encoding="utf-8")
    return ws


def _refused(ws):
    payload, _ = check_harden.run(["--workspace", str(ws)])
    assert payload["status"] == "violations", payload
    assert {v["kind"] for v in payload["violations"]} == {"sdc_lint"}
    assert not (ws / "harden" / "runs").exists(), "LibreLane ran"
    return payload


@pytest.mark.slow
def test_a_ps_time_unit_is_refused_before_librelane(tmp_path):
    payload = _refused(_two_clock_ws(
        tmp_path, "set_cmd_units -time ps\n" + TWO_CLOCK_SDC))
    assert "-time ps" in payload["violations"][0]["msg"]


@pytest.mark.slow
def test_a_missing_port_and_a_pathless_false_path_are_refused(tmp_path):
    payload = _refused(_two_clock_ws(tmp_path, TWO_CLOCK_SDC + (
        "set_input_delay 1 -clock aux [get_ports {no_such_port}]\n"
        "set_false_path -from [get_ports {ui_in[7]}] "
        "-to [get_ports {uo_out[0]}]\n")))
    msgs = " | ".join(v["msg"] for v in payload["violations"])
    assert "no_such_port" in msgs, msgs
    assert "matches no timing path" in msgs, msgs
    assert payload["violations"][0]["refs"] == ["harden/constraints.sdc"]


@pytest.mark.slow
def test_the_two_clock_sdc_reads_clean(tmp_path):
    ws = _two_clock_ws(tmp_path, TWO_CLOCK_SDC)
    assert _lint(ws) == []


def _lint(ws: Path) -> list[dict]:
    spec = speclib.load_spec(ws / "spec" / "spec.yaml")
    rtl = sorted((ws / "rtl").glob("*.v")) + sorted((ws / "rtl").glob("*.sv"))
    harden = ws / "harden"
    flow_sdc = ttlib.prepare_harden_sdc(spec, harden)
    pdk_root = check_harden._pdk_root()
    wrapper = harden / f"{ttlib.wrapper_name(spec)}.v"
    wrapper.write_text(ttlib.generate_tt_wrapper(spec), encoding="utf-8")
    override = ttlib.load_harden_override(
        harden / ttlib.HARDEN_OVERRIDE_NAME)
    config = ttlib.portable_config(ttlib.harden_config(
        spec, rtl, wrapper, pdk_root, override=override, flow_sdc=flow_sdc),
        harden)
    (harden / "config.json").write_text(json.dumps(config), encoding="utf-8")
    return check_harden.sdc_lint(ws, spec, rtl, harden,
                                 harden / "config.json", flow_sdc, pdk_root)


@pytest.mark.slow
def test_every_corpus_constraints_sdc_reads_clean(tmp_path):
    """Every block in the repo with a harden/constraints.sdc (today the
    PLL's digital half alone) passes the lint as committed."""
    found = sorted(p.parent.parent for top in ("blocks", "corpus")
                   for p in (REPO / top).glob("**/harden/constraints.sdc"))
    assert found, "no block has a constraints.sdc"
    for src in found:
        ws = tmp_path / src.relative_to(REPO)
        shutil.copytree(src, ws, ignore=shutil.ignore_patterns(
            "runs", "reports", "log"))
        assert _lint(ws) == [], src
