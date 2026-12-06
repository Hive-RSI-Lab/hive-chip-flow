"""check_harden re-checks spec.yaml must_keep on the netlist that ships
(#499): LibreLane re-synthesises and resizes in place and route, so a name
check_synth saw can be gone from final/nl/<wrapper>.nl.v."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))

import check_harden  # noqa: E402
from test_check_harden import CLEAN_CONNECTIVITY  # noqa: E402
from test_signoff_connectivity import flow_with_odb, harden  # noqa: E402

WRAPPER = "tt_um_counter8"


def final_netlist(keep_inv_name):
    """A LibreLane-style final netlist: the block flattened under the
    wrapper's instance, escaped names, a resizer buffer and fill cells."""
    return f"""module {WRAPPER} (clk,
    rst_n,
    uo_out);
 input clk;
 input rst_n;
 output [7:0] uo_out;

 wire _000_;
 wire \\u_counter8.keep_n ;
 wire net1;

 gf180mcu_fd_sc_mcu7t5v0__inv_1 \\u_counter8.{keep_inv_name}  (.I(net1),
    .ZN(\\u_counter8.keep_n ));
 gf180mcu_fd_sc_mcu7t5v0__buf_2 rebuffer3 (.I(_000_),
    .Z(net1));
 gf180mcu_fd_sc_mcu7t5v0__filltie FILLER_0_1 ();
endmodule
"""


def lost(out):
    return [v for v in out["violations"]
            if v["kind"] == "must_keep_removed_after_harden"]


@pytest.fixture
def harden_keep(tmp_path, monkeypatch, capsys):
    def go(keep_inv_name, keep):
        import test_check_harden
        real = test_check_harden.make_ws

        def make_ws(tp):
            ws = real(tp)
            spec = ws / "spec" / "spec.yaml"
            spec.write_text(spec.read_text("utf-8")
                            + f"must_keep: {json.dumps(keep)}\n", "utf-8")
            return ws
        import test_signoff_connectivity
        monkeypatch.setattr(test_signoff_connectivity, "make_ws", make_ws)

        def flow(cwd):
            done = flow_with_odb(cwd)
            (cwd / "runs" / "run" / "final" / "nl" / f"{WRAPPER}.nl.v"
             ).write_text(final_netlist(keep_inv_name), "utf-8")
            return done
        return harden(tmp_path, monkeypatch, capsys, flow, CLEAN_CONNECTIVITY)
    return go


def test_a_must_keep_inverter_renamed_by_the_resizer_fails(harden_keep):
    code, out = harden_keep("rebuffer12", ["u_keep_inv"])
    found = lost(out)
    assert code == 1, out
    assert [v["refs"] for v in found] == [["u_keep_inv"]]
    assert found[0]["severity"] == "error"
    assert f"final/nl/{WRAPPER}.nl.v" in found[0]["msg"]


def test_the_same_netlist_with_the_original_name_passes(harden_keep):
    code, out = harden_keep("u_keep_inv", ["u_keep_inv", "keep_n"])
    assert lost(out) == [], out


def test_no_must_keep_reads_no_netlist(harden_keep):
    code, out = harden_keep("rebuffer12", [])
    assert lost(out) == []


@pytest.mark.parametrize("name, kept", [
    ("u_keep_inv", True),             # an instance under the wrapper's
    ("u_counter8", True),             # an instance the name sits under
    ("keep_n", True),                 # a net
    ("uo_out", True),                 # a port bus, index dropped
    ("rebuffer3", True),
    ("keep", False),                  # a part of a name is not the name
    ("gf180mcu_fd_sc_mcu7t5v0__inv_1", False),   # a cell type is not a name
    ("u_gone", False),
])
def test_the_match_rule_is_check_synths(name, kept):
    have = check_harden.netlist_names(final_netlist("u_keep_inv"))
    assert (check_harden.must_keep_lost(have, [name]) == []) is kept


def test_a_slash_hierarchy_counts():
    assert check_harden.must_keep_lost({"u_top/u_keep_inv"},
                                       ["u_keep_inv"]) == []


def test_a_finished_flow_with_no_final_netlist_never_passes(tmp_path):
    flow_with_odb(tmp_path)     # final/nl holds a file, not <wrapper>.nl.v
    found = check_harden.must_keep_after_harden(
        tmp_path / "runs" / "run",
        {"top": "counter8", "must_keep": ["u_keep_inv"],
         "tt_pins": {"clk": "clk"}}, "counter8")
    assert [v["kind"] for v in found] == ["harden_missing_artifact"]
