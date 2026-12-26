"""engine/scripts/layout_gen.py: run a block's generator (docs/design.md
1.3, 5, "### M9."). Fast tests cover block/generator resolution refusals;
slow tests actually build the real mirror/r2r_dac corpus generators through
gdsfactory (no magic/klayout/netgen subprocess - fast enough on its own,
but marked slow anyway since it exercises the same real-tool-adjacent path
check_analog_drc.py etc. depend on and the corpus fixtures are the same
ones faults.py's own slow run already covers)."""
from __future__ import annotations

import json
import shutil
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
SCRIPTS = ENGINE / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))

import layout_gen  # noqa: E402
from checklib import CheckError  # noqa: E402

CORPUS = REPO / "corpus" / "ade"


def make_ws(tmp_path: Path, block: str) -> Path:
    ws = tmp_path / "ws"
    (ws / "layout").mkdir(parents=True)
    (ws / "layout_ref").mkdir(parents=True)
    shutil.copy2(CORPUS / block / "layout" / f"gen_{block}.py",
                ws / "layout" / f"gen_{block}.py")
    ws.joinpath("state.json").write_text(
        json.dumps({"version": 3, "skill": "ade", "block": block}),
        encoding="utf-8")
    return ws


def test_block_of_reads_state_json(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    ws.joinpath("state.json").write_text(
        json.dumps({"block": "mirror"}), encoding="utf-8")
    assert layout_gen.block_of(ws, None) == "mirror"


def test_block_of_explicit_overrides_state_json(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    ws.joinpath("state.json").write_text(
        json.dumps({"block": "mirror"}), encoding="utf-8")
    assert layout_gen.block_of(ws, "r2r_dac") == "r2r_dac"


def test_block_of_refuses_with_no_state_and_no_override(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    try:
        layout_gen.block_of(ws, None)
        assert False, "expected CheckError"
    except CheckError as exc:
        assert "cannot tell which block" in str(exc)


def test_load_generator_refuses_missing_generator(tmp_path):
    ws = tmp_path / "ws"
    (ws / "layout").mkdir(parents=True)
    try:
        layout_gen.load_generator(ws, "mirror")
        assert False, "expected CheckError"
    except CheckError as exc:
        assert "no layout generator" in str(exc)


def test_load_generator_refuses_generator_with_no_generate_function(tmp_path):
    ws = tmp_path / "ws"
    (ws / "layout").mkdir(parents=True)
    (ws / "layout" / "gen_mirror.py").write_text("x = 1\n", encoding="utf-8")
    try:
        layout_gen.load_generator(ws, "mirror")
        assert False, "expected CheckError"
    except CheckError as exc:
        assert "has no generate()" in str(exc)


@pytest.mark.slow
@pytest.mark.parametrize("block,cell,pins", [
    # M8's own subckt names and pins (netlist/<block>.cir); the DAC's
    # ground is node 0, a named net but not a pin
    ("mirror", "current_mirror", {"iref_node", "iout", "vdd", "vss"}),
    ("r2r_dac", "r2r_dac", {"bmsb", "blsb", "vout"}),
])
def test_build_writes_gds_and_abstract(tmp_path, block, cell, pins):
    ws = make_ws(tmp_path, block)
    gds_path, topcell, abstract_path, abstract = layout_gen.build(ws)
    assert gds_path.is_file()
    assert topcell == cell
    assert abstract_path.is_file()
    assert {p["name"] for p in abstract["pins"]} == pins
    on_disk = json.loads(abstract_path.read_text(encoding="utf-8"))
    assert on_disk == abstract


@pytest.mark.slow
def test_run_cli_reports_pins(tmp_path):
    # --out, not capsys: the GF180 pymacros "cells" package prints a stray
    # "(22, 0)" line the first time anything in the process imports it
    # (proved empirically running this suite - a vendor module-level side
    # effect), which would land ahead of the JSON on stdout if this test
    # happens to run first in the session.
    ws = make_ws(tmp_path, "mirror")
    out_path = tmp_path / "result.json"
    code = layout_gen.main(["--workspace", str(ws), "--out", str(out_path)])
    out = json.loads(out_path.read_text(encoding="utf-8"))
    assert code == 0, out
    assert out["status"] == "pass"
    assert set(out["pins"]) == {"iref_node", "iout", "vdd", "vss"}


# ---------------------------------------------------------- size corners
# Fast: the generators below return a tuple in place of a gdsfactory
# component, so no gdsfactory import. The real drawings run in the ade
# corpus's `size_corner_not_drawable` fault and in `drc` on every block.

@pytest.fixture
def corners(tmp_path, monkeypatch):
    """corners(generator source, sizing.yaml text or None) -> (facts,
    violations) of the block `blk` made of the two."""
    monkeypatch.setitem(sys.modules, "gdsfactory",
                        types.SimpleNamespace(clear_cache=lambda: None))
    monkeypatch.setattr(layout_gen, "_drawing", lambda comp: comp)

    def run(source, sizing):
        ws = tmp_path / "ws"
        shutil.rmtree(ws, ignore_errors=True)
        (ws / "layout").mkdir(parents=True)
        (ws / "layout" / "gen_blk.py").write_text(source, encoding="utf-8")
        (ws / "state.json").write_text('{"block": "blk"}', encoding="utf-8")
        if sizing is not None:
            (ws / "sizing").mkdir()
            (ws / "sizing" / "sizing.yaml").write_text(sizing,
                                                       encoding="utf-8")
        before = {p: p.read_bytes() for p in ws.rglob("*") if p.is_file()
                  and "__pycache__" not in p.parts}
        result = layout_gen.sizing_corners(ws)
        after = {p: p.read_bytes() for p in ws.rglob("*") if p.is_file()
                 and "__pycache__" not in p.parts}
        assert after == before      # the block's own files stay as they are
        return result
    return run


CAP_GEN = """
C_W = 30.0      # um
def generate():
    if C_W < 24.0:
        raise ValueError(f"no room for the plate contacts at {C_W} um")
    return (C_W,)
"""


def test_a_bound_the_generator_cannot_draw_is_named(corners):
    facts, found = corners(
        CAP_GEN, "c_w: {value: 30.0e-6, min: 20.0e-6, max: 60.0e-6}\n")
    [v] = found
    assert v["kind"] == "sizing_corner_not_drawable"
    assert v["severity"] == "error"
    assert (v["parameter"], v["value"]) == ("c_w", 20.0e-6)
    assert "c_w = 20.0 um" in v["msg"] and "plate contacts" in v["msg"]
    assert facts == {"drawn": 1, "refused": 1, "not_tried": {}}


def test_the_bound_narrowed_to_what_draws_passes(corners):
    facts, found = corners(
        CAP_GEN, "c_w: {value: 30.0e-6, min: 24.0e-6, max: 60.0e-6}\n")
    assert found == []
    assert facts == {"drawn": 2, "refused": 0, "not_tried": {}}


def test_every_step_of_a_count_is_drawn(corners):
    """A bank typed for 4 units draws at neither 3 nor 5 (min and max may
    both draw where a value between them does not)."""
    source = ("M_BUF, W = 4, 1.0\n"
              "def generate():\n"
              "    if M_BUF % 2:\n"
              "        raise ValueError('odd')\n"
              "    return (M_BUF, W)\n")
    facts, found = corners(source,
                           "m_buf: {value: 4, min: 2, max: 8, grid: 1}\n")
    assert [v["value"] for v in found] == [3, 5, 7]
    assert "m_buf = 3 is inside its bounds (2 to 8)" in found[0]["msg"]
    assert facts["drawn"] == 3      # 2, 6 and 8; 4 is the block's own


def test_a_generator_that_reads_sizing_yaml_is_drawn_from_it(corners):
    source = ("from pathlib import Path\n"
              "import yaml\n"
              "def generate():\n"
              "    p = Path(__file__).parents[1] / 'sizing' / 'sizing.yaml'\n"
              "    w = float(yaml.safe_load(p.read_text())['w']['value'])\n"
              "    if w > 4e-6:\n"
              "        raise ValueError('too wide')\n"
              "    return (w,)\n")
    facts, found = corners(
        source, "w: {value: 2.0e-6, min: 1.0e-6, max: 5.0e-6}\n")
    assert [(v["parameter"], v["value"]) for v in found] == [("w", 5.0e-6)]
    assert facts["drawn"] == 1


def test_a_size_the_drawing_does_not_follow_is_listed(corners):
    source = "WIDTH = 2.0\ndef generate():\n    return (WIDTH,)\n"
    facts, found = corners(
        source, "w: {value: 2.0e-6, min: 1.0e-6, max: 5.0e-6}\n"
                "l: {value: 1.0e-6, min: 1.0e-6, max: 1.0e-6}\n")
    assert found == []
    assert facts["drawn"] == 0
    assert "no constant W at module level" in facts["not_tried"]["w"]
    assert facts["not_tried"]["l"] == "its bounds allow no value but its own"


def test_a_size_tied_by_ratio_moves_with_its_partner(corners):
    source = ("W_A = 2.0\nW_B = 4.0\n"
              "def generate():\n"
              "    if W_B % W_A:\n"
              "        raise ValueError('not a whole multiple')\n"
              "    return (W_A, W_B)\n")
    facts, found = corners(
        source,
        "w_a: {value: 2.0e-6, min: 1.0e-6, max: 3.0e-6, grid: 1.0e-6}\n"
        "w_b: {value: 4.0e-6, min: 2.0e-6, max: 6.0e-6, grid: 1.0e-6,"
        " ratio_of: w_a, ratio_step: 1}\n")
    # w_a at 3 um takes w_b from 4 um, which is no multiple of it, to 3 um
    assert found == []
    assert facts == {"drawn": 4, "refused": 0, "not_tried": {}}


def test_numbers_yaml_reads_as_text_are_numbers(corners):
    facts, found = corners(
        CAP_GEN, "c_w: {value: 30e-06, min: 25e-06, max: 60e-06}\n")
    assert found == [] and facts["drawn"] == 2


@pytest.mark.parametrize("sizing,why", [
    ("c_w: {value: 30.0e-6, min: 24.0e-6}\n", "needs a number"),
    ("c_w: {value: 30.0e-6, min: 60.0e-6, max: 24.0e-6}\n", "above max"),
    ("- c_w\n", "must be a mapping"),
])
def test_bounds_that_cannot_be_read_are_refused(corners, sizing, why):
    with pytest.raises(CheckError, match=why):
        corners(CAP_GEN, sizing)


def test_a_block_that_does_not_draw_from_a_copy_is_refused(corners):
    source = "def generate():\n    raise ValueError('needs ../other')\n"
    with pytest.raises(CheckError, match="were not tried.*needs ../other"):
        corners(source, "w: {value: 2.0e-6, min: 1.0e-6, max: 5.0e-6}\n")


def test_a_block_with_no_sizing_says_so(corners):
    facts, found = corners(CAP_GEN, None)
    assert found == [] and facts["drawn"] == 0
    assert facts["not_tried"] == {"*": "the block has no sizing/sizing.yaml"}
