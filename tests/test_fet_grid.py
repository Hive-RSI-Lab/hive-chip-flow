"""Every generator's fets keep the gate poly whole at a half-step W (C11p).

The PDK's draw_nfet()/draw_pfet(), given a W that ends on a half step of
the 5 nm grid, rounds the gate's body down and its contact head up and
leaves a 5 nm poly gap: an open gate. C11l found it in a PLL sweep sample
(22.13 um over 4 units = 5.5325) and snapped the PLL's own calls; C11p
moved the snap into layoutlib.fet(), which the corpus generators now draw
every fet through, and C11s the PLL's own fet_cell and ring_dev_cell
onto it. The test runs each generator with its fets drawn half a
grid step wider than its own sizing and counts each cell's gate poly."""
from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "lib"))

import layoutlib  # noqa: E402

POLY = (30, 0)
HALF = 0.0025  # half the 5 nm grid, in um

GENERATORS = {
    "ota": "corpus/ade/ota/layout/gen_ota.py",
    "mirror": "corpus/ade/mirror/layout/gen_mirror.py",
    "comparator": "corpus/ade/comparator/layout/gen_comparator.py",
    "dac_tile": "corpus/msde/dac_tile/analog/layout/gen_dac_tile_analog.py",
    "sensor_counted":
        "corpus/msde/sensor_counted/analog/layout/gen_sensor_counted_analog.py",
    "pll": "blocks/pll/analog/layout/gen_pll_analog.py",
}


def poly_pieces(cell) -> int:
    import klayout.db as kdb
    reg = kdb.Region()
    for b in layoutlib.layer_boxes(cell, POLY):
        reg.insert(kdb.Box(*(round(v * 1000) for v in b)))
    return len(list(reg.merged().each()))


def load(rel: str):
    path = REPO / rel
    spec = importlib.util.spec_from_file_location(
        f"fetgrid_{path.stem}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def draws_pdk_fet_directly(path: Path) -> list[int]:
    """Lines of `path` that reach the PDK's draw_nfet/draw_pfet itself."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return sorted(n.lineno for n in ast.walk(tree)
                  if isinstance(n, ast.Attribute)
                  and n.attr in ("draw_nfet", "draw_pfet"))


@pytest.mark.parametrize("kind", ["n", "p"])
@pytest.mark.parametrize("kw", [{}, {"bulk": "Bulk Tie"},
                                {"gate_con_pos": "top"}])
@pytest.mark.parametrize("w", [5.5325, 4.0025, 2.0025, 1.4425])
def test_fet_gate_poly_is_one_piece_at_half_step_widths(kind, kw, w):
    draw_fet, _ = layoutlib.gf180_cells()
    assert poly_pieces(layoutlib.fet(draw_fet, kind, w, 0.5025, **kw)) == 1


@pytest.mark.parametrize("kind", ["n", "p"])
@pytest.mark.parametrize("nf", [2, 3])
@pytest.mark.parametrize("w", [5.5325, 4.0025, 1.5025])
def test_multi_finger_fet_has_one_whole_gate_per_finger(kind, nf, w):
    draw_fet, _ = layoutlib.gf180_cells()
    cell = layoutlib.fet(draw_fet, kind, w, 0.5025, nf=nf,
                         gate_con_pos="top", inter_sd_l=0.52)
    assert poly_pieces(cell) == nf


@pytest.mark.parametrize("kind,well", [("n", 0), ("p", 1)])
def test_only_a_p_fet_sits_in_an_n_well(kind, well):
    draw_fet, _ = layoutlib.gf180_cells()
    cell = layoutlib.fet(draw_fet, kind, 4.0, 0.5)
    nwell = layoutlib.layer_boxes(cell, layoutlib.GF180_LAYER["nwell"])
    assert len(nwell) == well


def test_fet_refuses_an_unknown_kind():
    draw_fet, _ = layoutlib.gf180_cells()
    with pytest.raises(layoutlib.LayoutError):
        layoutlib.fet(draw_fet, "x", 2.0, 0.28)


def test_on_grid():
    assert layoutlib.on_grid(5.5325) in (5.53, 5.535)
    assert layoutlib.on_grid(0.28) == 0.28
    assert layoutlib.on_grid(2.0024) == 2.0


@pytest.mark.parametrize("rel", sorted(GENERATORS.values()))
def test_generator_draws_fets_only_through_layoutlib(rel):
    assert draws_pdk_fet_directly(REPO / rel) == [], rel


@pytest.mark.parametrize("name", sorted(GENERATORS))
def test_generator_fets_whole_at_half_step_width(name, monkeypatch):
    real, drawn = layoutlib.fet, []

    def wider(draw_fet, kind, w, l, **kw):
        cell = real(draw_fet, kind, w + HALF, l, **kw)
        drawn.append((kind, w + HALF, l, kw.get("nf", 1), cell))
        return cell

    monkeypatch.setattr(layoutlib, "fet", wider)
    monkeypatch.chdir((REPO / GENERATORS[name]).parent)
    load(GENERATORS[name]).generate()
    assert drawn, f"{name} drew no fet through layoutlib.fet"
    # one gate poly per finger: the PDK cell does not join them in poly
    bad = [(k, w, l, nf) for k, w, l, nf, c in drawn
           if poly_pieces(c) != nf]
    assert not bad, f"{name}: open gate poly at {bad}"
