"""engine/scripts/calibrate_magic_sidewall.py (#395): the coupling fit,
the PDK-rule read and the generated DEF. The real calibration runs magic
some hundred times and is run by hand; tests/test_pexlib.py's slow
fixture test checks what it wrote."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))

import calibrate_magic_sidewall as cal  # noqa: E402
import pexlib  # noqa: E402
import pytest  # noqa: E402


def test_fit_coupling_recovers_a_and_b():
    s = [0.28, 0.42, 0.56, 1.12, 2.24]
    A, B = cal.fit_coupling(s, [52.0 / (x + 0.19) for x in s])
    assert (A, B) == (pytest.approx(52.0), pytest.approx(0.19))


def test_pdk_rules_take_the_first_line_and_refuse_a_missing_one():
    text = "".join(f" defaultsidewall allm{i} metal{i} {i}0 0.{i}\n"
                   f" defaultsidewall allm{i} metal{i} 99 9\n"
                   for i in range(1, 6))
    assert cal.pdk_rules(text)["Metal3"] == (30.0, 0.3)
    with pytest.raises(pexlib.PexError, match="allm5 metal5"):
        cal.pdk_rules(text.replace("allm5", "allm9"))


def test_a_pair_sits_at_the_asked_spacing_in_the_def():
    ws = cal.pair("Metal2", 4)
    assert ws[1][1] - ws[0][1] == pytest.approx(0.28 + 4 * 0.28)
    d = cal.wires_def("Metal2", ws)
    assert "NETS 2 ;" in d and "ROUTED Metal2 ( 20000 40000 ) ( * 240000 )" in d
    assert len(cal.pair("Metal5", None)) == 1
