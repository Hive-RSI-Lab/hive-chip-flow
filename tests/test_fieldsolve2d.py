"""engine/lib/fieldsolve2d.py: the 2D field solve that is #395's reference
for the PEX cross-check - checked against the one exact case, and the
figures shipped in engine/reference/magic_sidewall_cal.yaml checked to be
the solver's own (on a coarser grid, so the test stays fast)."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "lib"))

import fieldsolve2d  # noqa: E402
import pexlib  # noqa: E402
import pytest  # noqa: E402
import yaml  # noqa: E402


def test_a_round_wire_over_ground_lands_on_the_closed_form():
    solved, exact = fieldsolve2d.round_wire_over_ground(
        0.5, 2.0, h=0.02, slices=20)
    assert solved == pytest.approx(exact, rel=0.01)


def test_two_wires_give_a_symmetric_matrix_with_positive_ground_cap():
    m = fieldsolve2d.STACK["Metal2"]
    z0, z1, w, s = m["z"], m["z"] + m["t"], m["w"], m["s"]
    C = fieldsolve2d.solve([(-s / 2 - w, -s / 2, z0, z1),
                            (s / 2, s / 2 + w, z0, z1)], h=0.02)
    assert C[0, 1] == pytest.approx(C[1, 0], rel=1e-6)
    assert C[0, 0] == pytest.approx(C[1, 1], rel=1e-3)
    assert C[0, 1] < 0 < C[0, 0] + C[0, 1]


@pytest.mark.parametrize("case,spacing_x", [("iso", None), ("s1", 1)])
def test_the_shipped_reference_is_the_solvers(case, spacing_x):
    ref = yaml.safe_load(pexlib.SIDEWALL_CAL.read_text(encoding="utf-8")
                         )["reference"]["Metal2"][case]
    got = fieldsolve2d.layer_case("Metal2", spacing_x, h=0.02)
    assert got["ctot"] == pytest.approx(ref["ctot"], rel=0.02), got
    assert got["cc"] == pytest.approx(ref["cc"], rel=0.02, abs=1e-9), got
