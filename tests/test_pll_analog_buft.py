"""blocks/pll/analog over the m_buft bounds (C11n).

sizing.yaml lets the optimiser pick m_buft = 2..8 (the MP_BUFT / MN_BUFT
unit count), but the generator's rows typed four units of each: the vref
bank in mix_n (BUFT BUFT B1 BUFT BUFT) and the vbp bank in cp_p. Any
other count stopped the draw with "MP_BUFT: 4 units placed, 3 wanted",
and ten PEX sweep samples (m_buft 3..7) came back with no layout. The
rows now build both banks from M_BUFT, common centroid about their
middle, the odd unit on it. The fast tests check the banks and draw the
block across the bounds; the slow ones run LVS at both ends."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_analog_lvs  # noqa: E402
import optimise  # noqa: E402
from test_pll_analog_grid import BLOCK, GEN, SAMPLE, load_gen, stage  # noqa: E402,E501

SIZING = optimise.load_sizing_yaml(BLOCK / "sizing" / "sizing.yaml")
M_MIN, M_MAX = int(SIZING["m_buft"]["min"]), int(SIZING["m_buft"]["max"])
MS = list(range(M_MIN, M_MAX + 1))


def counts(units: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for u in units:
        out[u] = out.get(u, 0) + 1
    return out


@pytest.mark.parametrize("m", MS)
def test_banks_hold_m_buft_units_about_their_middle(m):
    mod = load_gen(BLOCK / "layout" / GEN)
    vref, vbp = mod.vref_bank(m), mod.vbp_bank(m)
    assert counts(vref) == {"MN_BUFT": m, "MN_B1": 1}, vref
    # the vbp bank's other units do not change with m
    assert counts(vbp) == {"MP_BUFT": m, "MP_T4": 4, "MP_T2": 2,
                           "MP_T1A": 1, "MP_T1B": 1, "MP_B2": 1,
                           "MP_B1": 1}, vbp
    # MP_BUFT and MP_T4 mirror about the bank's middle: same centroid as
    # the B1/B2 pair they bias against
    for dev in ("MP_BUFT", "MP_T4", "MP_T2"):
        pos = [i for i, u in enumerate(vbp) if u == dev]
        assert sum(pos) * 2 == (len(vbp) - 1) * len(pos), (dev, vbp)
    i = vref.index("MN_B1")
    assert abs(i - (len(vref) - 1 - i)) <= 1, vref


def test_m_buft_4_keeps_the_banks_as_drawn_before():
    mod = load_gen(BLOCK / "layout" / GEN)
    assert mod.vref_bank(4) == ["MN_BUFT", "MN_BUFT", "MN_B1", "MN_BUFT",
                                "MN_BUFT"]
    assert [u[3:] for u in mod.vbp_bank(4)] == [
        "BUFT", "T4", "BUFT", "T4", "T2", "T1A", "B2", "B1", "T1B", "T2",
        "T4", "BUFT", "T4", "BUFT"]


# both bounds and an odd count next to each; the default 4 draws in the
# other PLL tests (the fast suite runs on a CPU budget)
@pytest.mark.parametrize("m", sorted({M_MIN, M_MIN + 1, M_MAX - 1, M_MAX}))
def test_block_draws_over_the_m_buft_bounds(tmp_path, m):
    # generate() refuses a device whose units the rows do not all place
    ws = stage(tmp_path, {**SAMPLE, "m_buft": m})
    mod = load_gen(ws / "layout" / GEN)
    assert mod.M_BUFT == m
    mod.generate()


@pytest.mark.slow
@pytest.mark.parametrize("m", [M_MIN, M_MAX])
def test_m_buft_bounds_pass_lvs(tmp_path, m):
    ws = stage(tmp_path, {**SAMPLE, "m_buft": m})
    out = tmp_path / "lvs.json"
    check_analog_lvs.main(["--workspace", str(ws), "--out", str(out)])
    r = json.loads(out.read_text(encoding="utf-8"))
    assert r["extractors"] == {"netgen": "match", "klayout": "match"}, \
        r["violations"]
