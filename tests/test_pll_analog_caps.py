"""blocks/pll/analog's loop-filter caps over their sizing bounds (C11h).

The generator used to start C1 at a fixed row and grow C2 up from a lower
one, so at a large c1_w + c2_w the two MIM top plates met: they extracted
as one cap, vfilt shorted to vctrl, and LVS (netgen) counted one cap_mim
against two. These draw the block at the corners of the c1_w/c2_w bounds
sizing.yaml allows and check the plates stay apart, and the slow one runs
the real LVS at the largest sum.

C11k: below ~22 um C2's top plate could not reach the vctrl track the
generator straps it on, so it refused c2_w = 20..26 (in the bounds) with
"off the plate"; it now jogs up to the track on metal5. Every corner must
draw, and the second slow test runs DRC and LVS at the smallest C2.

C11m: one MIM over 100 x 100 um breaks MIMTM.8b/.11, and the bounds let
c1_w reach 110 um, so every layout past 100 failed DRC. c1_w now stops at
100 um and the generator refuses a bigger cap; the largest caps in bounds
pass DRC and LVS."""
from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "lib"))

import check_analog_lvs  # noqa: E402
import check_pex_sim  # noqa: E402
import optimise  # noqa: E402

BLOCK = REPO / "blocks" / "pll" / "analog"
GEN = "gen_pll_analog.py"
FUSETOP = (75, 0)   # GF180 MIM top plate
MIMTM_6 = 0.6       # top plate to top plate, um
MIM_SIDE_MAX = 100.0  # MIMTM.8b: one MIM cap at most 10000 um2

SIZING = optimise.load_sizing_yaml(BLOCK / "sizing" / "sizing.yaml")


def _bound(name: str, end: str) -> float:
    return float(SIZING[name][end]) * 1e6


CORNERS = [(_bound("c1_w", "max"), _bound("c2_w", "max")),
           (_bound("c1_w", "min"), _bound("c2_w", "max")),
           (_bound("c1_w", "max"), _bound("c2_w", "min")),
           (_bound("c1_w", "min"), _bound("c2_w", "min"))]


def stage(tmp_path: Path, c1_um: float, c2_um: float) -> Path:
    """A copy of the block whose generator and sizing.yaml carry
    c1_w/c2_w = c1_um/c2_um (the generator types its sizes as constants)."""
    ws = tmp_path / "ws"
    shutil.copytree(BLOCK, ws, ignore=shutil.ignore_patterns(
        "*.gds", "__pycache__", "reports", "*.lock"))
    gen = ws / "layout" / GEN
    src, n = re.subn(r"^C1_W, C2_W = .*$", f"C1_W, C2_W = {c1_um!r}, "
                     f"{c2_um!r}", gen.read_text(encoding="utf-8"),
                     count=1, flags=re.M)
    assert n == 1, f"{GEN} no longer types C1_W, C2_W on one line"
    gen.write_text(src, encoding="utf-8")
    sizing = optimise.load_sizing_yaml(ws / "sizing" / "sizing.yaml")
    sizing["c1_w"]["value"] = c1_um * 1e-6
    sizing["c2_w"]["value"] = c2_um * 1e-6
    optimise.write_sizing_yaml(ws / "sizing" / "sizing.yaml", sizing)
    return ws


def top_plates(ws: Path) -> list[tuple[float, float, float, float]]:
    """The merged FuseTop shapes of the block drawn in ws, as um boxes."""
    import importlib.util
    import klayout.db as kdb
    spec = importlib.util.spec_from_file_location(
        f"gen_pll_{id(ws)}", ws / "layout" / GEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    gds = ws / "plates.gds"
    mod.generate().write_gds(str(gds))
    ly = kdb.Layout()
    ly.read(str(gds))
    region = kdb.Region(ly.top_cell().begin_shapes_rec(
        ly.find_layer(*FUSETOP))).merged()
    return [(p.bbox().left * ly.dbu, p.bbox().bottom * ly.dbu,
             p.bbox().right * ly.dbu, p.bbox().top * ly.dbu)
            for p in region.each()]


@pytest.mark.parametrize("c1_um,c2_um", CORNERS)
def test_mim_top_plates_stay_apart_over_the_bounds(tmp_path, c1_um, c2_um):
    plates = top_plates(stage(tmp_path, c1_um, c2_um))
    assert len(plates) == 2, plates
    (a, b) = plates
    gap = max(b[0] - a[2], a[0] - b[2], b[1] - a[3], a[1] - b[3])
    assert gap >= MIMTM_6, (c1_um, c2_um, plates)
    sides = sorted(round(p[2] - p[0], 3) for p in plates)
    assert sides == sorted([round(c1_um, 3), round(c2_um, 3)])


def netgen_lvs_two_mims(tmp_path: Path, ws: Path) -> None:
    out = tmp_path / "lvs.json"
    check_analog_lvs.main(["--workspace", str(ws), "--out", str(out)])
    import json
    r = json.loads(out.read_text(encoding="utf-8"))
    # klayout's LVS of this block disagrees at the default sizing too, a
    # separate open finding; netgen is the extractor this rung is about
    assert r["extractors"]["netgen"] == "match", r["violations"]
    ref = (ws / "netlist" / "pll_analog.cir").read_text(encoding="utf-8")
    ext = (ws / "log" / "lvs" / "pll_analog.spice").read_text(
        encoding="utf-8")
    assert check_pex_sim.mim_count(ref, "pll_analog") == 2
    assert check_pex_sim.mim_count(ext, "pll_analog") == 2


def test_c1_bound_fits_one_mim():
    # a C1 side the optimiser may pick must be one legal MIM
    assert _bound("c1_w", "max") <= MIM_SIDE_MAX + 1e-6
    assert _bound("c2_w", "max") <= MIM_SIDE_MAX + 1e-6


def test_generator_refuses_a_mim_over_the_area_limit(tmp_path):
    import importlib.util
    import layoutlib
    ws = stage(tmp_path, MIM_SIDE_MAX + 10.0, _bound("c2_w", "min"))
    spec = importlib.util.spec_from_file_location(
        f"gen_pll_{id(ws)}", ws / "layout" / GEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with pytest.raises(layoutlib.LayoutError, match="MIMTM.8b"):
        mod.generate()


def drc_clean(tmp_path: Path, ws: Path) -> None:
    import check_analog_drc
    import json
    out = tmp_path / "drc.json"
    code = check_analog_drc.main(["--workspace", str(ws), "--out", str(out)])
    drc = json.loads(out.read_text(encoding="utf-8"))
    assert (code, drc["status"]) == (0, "pass"), drc


@pytest.mark.slow
def test_largest_caps_pass_drc_and_netgen_lvs_with_two_mims(tmp_path):
    """C11m: C1 and C2 at their largest in bounds are DRC clean (no
    MIMTM.8b/.11) and LVS matches."""
    c1_um, c2_um = CORNERS[0]
    ws = stage(tmp_path, c1_um, c2_um)
    drc_clean(tmp_path, ws)
    netgen_lvs_two_mims(tmp_path, ws)


@pytest.mark.slow
def test_smallest_c2_passes_drc_and_netgen_lvs_with_two_mims(tmp_path):
    """C11k: the metal5 jog from C2's plate up to vctrl is DRC clean and
    leaves the two caps apart, at a large C1 beside the smallest C2."""
    c1_um, c2_um = CORNERS[2]
    ws = stage(tmp_path, c1_um, c2_um)
    drc_clean(tmp_path, ws)
    netgen_lvs_two_mims(tmp_path, ws)


def _gen_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "gen_pll_jogs", BLOCK / "layout" / GEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_jog_must_clear_another_nets_jog():
    """Two nets' metal5 jogs are held apart like a jog and a strap: two
    jogs side by side 0.4 um apart short, the same net's do not."""
    gen = _gen_module()
    a = ("vctrl", 0.0, 0.0, 1.0, 10.0)
    b = ("vfilt", 1.4, 0.0, 2.4, 10.0)
    with pytest.raises(gen.layoutlib.LayoutError, match="vfilt strap jog"):
        gen.check_jogs([a, b], [])
    gen.check_jogs([a, ("vctrl",) + b[1:]], [])
    far = ("vfilt", 1.0 + gen.M5_CLEAR, 0.0, 2.0 + gen.M5_CLEAR, 10.0)
    gen.check_jogs([a, far], [])
