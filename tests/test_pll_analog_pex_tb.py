"""blocks/pll/analog's post-layout bench steps finely enough at both VCO ends.

The slow-end run (vctrl = 0.3 V) took a 250 ps max step, sized for the
9.2 MHz the schematic gives there. Extracted layouts run that end near
150 MHz, ~26 steps a period, and the order of the extracted netlist's R/C
elements then moved f_lo by up to 4 % and Kvco with it, on one GDS: five
extractions of one layout gave Kvco 69.8..71.9 MHz/V on this bench and
70.6537 on every one at 25 ps. Neither end can run faster than
vco_fmax_ff_mhz's ceiling, so each end's max step must give at least
STEPS_PER_PERIOD steps a period there.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
BLOCK = REPO / "blocks" / "pll" / "analog"
BENCH = BLOCK / "layout_ref" / "pll_analog_pex_tb.cir"
STEPS_PER_PERIOD = 100

_UNIT = {"f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3}


def _seconds(s: str) -> float:
    m = re.fullmatch(r"([0-9.]+)([fpnum]?)", s.strip().lower())
    assert m, f"not a time: {s!r}"
    return float(m.group(1)) * _UNIT.get(m.group(2), 1.0)


def _max_steps() -> list[float]:
    """The `tsx` each pass of the frequency loop sets, in order."""
    text = BENCH.read_text()
    found = re.findall(r'^\s*set\s+tsx\s*=\s*"([^"]+)"', text, re.M)
    assert re.search(r"^\s*tran\s+\$tsx\s+\$tex\s+0\s+\$tsx\s*$", text, re.M), \
        "the bench's tran no longer takes $tsx as its max step"
    return [_seconds(s) for s in found]


def _fmax_ceiling_hz() -> float:
    spec = yaml.safe_load((BLOCK / "spec" / "spec.yaml").read_text())
    for m in spec["measures"]:
        if m.get("name") == "vco_fmax_ff_mhz":
            return float(m["bounds"]["max"]) * 1e6
    raise AssertionError("spec.yaml has no vco_fmax_ff_mhz bound")


def test_both_vco_ends_step_finely_enough_at_the_fmax_ceiling():
    steps = _max_steps()
    assert len(steps) == 2, f"expected a fast-end and a slow-end step, got {steps}"
    period = 1.0 / _fmax_ceiling_hz()
    for name, tsx in zip(("fast end", "slow end"), steps):
        assert period / tsx >= STEPS_PER_PERIOD, (
            f"{name}: max step {tsx * 1e12:g} ps is {period / tsx:.0f} steps a "
            f"period at {1e-6 / period:g} MHz, under {STEPS_PER_PERIOD}")


def test_the_step_check_reads_a_coarse_step_as_too_coarse():
    period = 1.0 / _fmax_ceiling_hz()
    assert period / _seconds("250p") < STEPS_PER_PERIOD
    assert period / _seconds("25p") >= STEPS_PER_PERIOD
