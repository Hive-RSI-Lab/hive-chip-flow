"""blocks/pll/analog at an off-grid sampled sizing (C11l).

A PEX sweep sample (w_bufp = 22.13 um over 4 units) failed netgen LVS:
two layout nets too many, vctrl and vdump crossed, two pfet gates with
nothing on them. The cause was the PDK fet cell, not the routing: given a
W that ends on a half step of the 5 nm grid (22.13 / 4 = 5.5325 um), it
rounds the gate's body down (top at W + 0.3 -> 5.830) and its contact
head up (bottom at 5.835), leaving a 5 nm poly gap, so every buffer-row
gate was cut off from its contact. The generator now hands the cell W
and L on the 5 nm grid. The fast test checks the cells; the slow one runs
netgen LVS at the whole sample's sizing."""
from __future__ import annotations

import ast
import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "lib"))

import check_analog_lvs  # noqa: E402
import optimise  # noqa: E402

BLOCK = REPO / "blocks" / "pll" / "analog"
GEN = "gen_pll_analog.py"
POLY = (30, 0)

# the failing sample's sizing, sizing.yaml units (m; m_buft a count)
SAMPLE = {
    "w_bp": 5.61e-06, "l_bp": 1.9e-06, "w_b1": 2.69e-06, "l_b1": 2e-06,
    "w_b2": 3.76e-06, "l_b2": 1.07e-06, "rb_l": 0.00025773,
    "rbt_l": 0.00018344, "w_cpn": 1.962e-05, "l_cpn": 2e-06,
    "w_cpp": 3.995e-05, "l_cpp": 2e-06, "w_swn": 1.44e-06,
    "w_swp": 5.28e-06, "l_sw": 4.7e-07, "r1_l": 0.00013533,
    "c1_w": 7.218e-05, "c2_w": 3.989e-05, "w_v2i": 1.072e-05,
    "l_v2i": 1.03e-06, "rv2i_l": 2.906e-05, "w_flr": 1.62e-06,
    "l_flr": 2e-06, "w_v2ip": 1.2e-05, "w_v2in": 3.86e-06,
    "l_v2i2": 4.9e-07, "w_sp": 8.3e-06, "w_sn": 5.24e-06, "l_s": 5.9e-07,
    "w_rp": 5.22e-06, "w_rn": 3.85e-06, "l_r": 2.8e-07, "w_gp": 4.45e-06,
    "w_gn": 3.28e-06, "w_op": 1.651e-05, "w_on": 7.42e-06, "m_buft": 4,
    "w_bufp": 2.213e-05, "l_bufp": 7.5e-07, "w_bufn": 1.089e-05,
    "l_bufn": 1e-06, "w_bufln": 4.82e-06, "w_buflp": 4.74e-06,
    "l_bufl": 1.78e-06, "w_cl": 3.786e-05, "l_cl": 2e-06,
}


def load_gen(path: Path):
    spec = importlib.util.spec_from_file_location(f"gen_pll_{id(path)}",
                                                  path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def poly_pieces(cell) -> int:
    import klayout.db as kdb
    import layoutlib
    reg = kdb.Region()
    for b in layoutlib.layer_boxes(cell, POLY):
        reg.insert(kdb.Box(*(round(v * 1000) for v in b)))
    return len(list(reg.merged().each()))


@pytest.mark.parametrize("kind", ["p", "n"])
@pytest.mark.parametrize("w", [22.13 / 4, 10.89 / 2, 4.0025, 1.4425])
def test_fet_cell_gate_poly_is_one_piece_at_half_grid_widths(kind, w):
    import layoutlib
    mod = load_gen(BLOCK / "layout" / GEN)
    draw_fet, _ = layoutlib.gf180_cells()
    assert poly_pieces(mod.fet_cell(draw_fet, kind, w, 0.75)) == 1, (kind, w)


def stage(tmp_path: Path, sizing: dict) -> Path:
    """A copy of the block whose sizing.yaml and generator constants (the
    generator types its sizes as constants: W_BUFP for w_bufp, in um) carry
    `sizing`."""
    ws = tmp_path / "ws"
    shutil.copytree(BLOCK, ws, ignore=shutil.ignore_patterns(
        "*.gds", "__pycache__", "reports", "*.lock", "log"))
    y = optimise.load_sizing_yaml(ws / "sizing" / "sizing.yaml")
    assert set(sizing) == set(y), set(sizing) ^ set(y)
    for k, v in sizing.items():
        y[k]["value"] = v
    optimise.write_sizing_yaml(ws / "sizing" / "sizing.yaml", y)
    gen = ws / "layout" / GEN
    src = gen.read_text(encoding="utf-8")
    want = {k.upper(): (int(v) if k.startswith("m_") else round(v * 1e6, 6))
            for k, v in sizing.items()}
    lines, inserts, done = src.split("\n"), {}, set()
    for node in ast.parse(src).body:
        if not isinstance(node, ast.Assign):
            continue
        names = []
        for t in node.targets:
            names += ([t.id] if isinstance(t, ast.Name) else
                      [e.id for e in getattr(t, "elts", [])
                       if isinstance(e, ast.Name)])
        hit = [n for n in names if n in want and n not in done]
        if hit:
            inserts.setdefault(node.end_lineno, []).extend(
                f"{n} = {want[n]!r}" for n in hit)
            done.update(hit)
    assert done == set(want), set(want) - done
    for ln in sorted(inserts, reverse=True):
        lines[ln:ln] = inserts[ln]
    gen.write_text("\n".join(lines), encoding="utf-8")
    return ws


@pytest.mark.slow
def test_half_grid_sample_passes_netgen_lvs(tmp_path):
    ws = stage(tmp_path, SAMPLE)
    out = tmp_path / "lvs.json"
    check_analog_lvs.main(["--workspace", str(ws), "--out", str(out)])
    r = json.loads(out.read_text(encoding="utf-8"))
    # C11q: its resistors split into serpentine segments and its fets split
    # into fingers off the 5 nm grid draw 0.01-0.02 um short or long;
    # klayout compares W and L within netgen's 1 %, so both must match
    assert r["extractors"] == {"netgen": "match", "klayout": "match"}, \
        r["violations"]
