"""blocks/pll/analog's post-layout bench steps finely enough at both VCO ends.

The slow-end run (vctrl = 0.3 V) took a 250 ps max step, sized for the
9.2 MHz the schematic gives there. Extracted layouts run that end near
150 MHz, ~26 steps a period, and the order of the extracted netlist's R/C
elements then moved f_lo by up to 4 % and Kvco with it, on one GDS: five
extractions of one layout gave Kvco 69.8..71.9 MHz/V on this bench and
70.6537 on every one at 25 ps. Neither end can run faster than
vco_fmax_ff_mhz's ceiling, so each end's max step must give at least
STEPS_PER_PERIOD steps a period there.

That is needed, not enough: at 25 ps Kvco was still moving with the step,
3.4 % to 10 ps on one sizing and 1 % on one whose slow end gave ~1200
steps a period. So the slow end steps at SLOW_END_MAX_STEP, and the slow
test runs the bench on two extracted layouts (tests/fixtures/pll_pex_step)
at its own step and at half of it: Kvco must move under CONVERGED_PCT.
"""
from __future__ import annotations

import gzip
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
BLOCK = REPO / "blocks" / "pll" / "analog"
BENCH = BLOCK / "layout_ref" / "pll_analog_pex_tb.cir"
STEPS_PER_PERIOD = 100
SLOW_END_MAX_STEP = 10e-12
FIXTURES = REPO / "tests" / "fixtures" / "pll_pex_step"
CONVERGED_PCT = 0.5
sys.path.insert(0, str(REPO / "engine" / "lib"))

# the bench's corner tokens at the typical corner, as pex_sim fills them
TYPICAL = {"corner": "typical", "res_corner": "res_typical",
           "mim_corner": "mimcap_typical", "temp_c": 27, "vdd": "3.3"}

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


def test_slow_end_steps_no_coarser_than_the_converged_step():
    slow = _max_steps()[1]
    assert slow <= SLOW_END_MAX_STEP, (
        f"slow end: max step {slow * 1e12:g} ps, coarser than the "
        f"{SLOW_END_MAX_STEP * 1e12:g} ps whose Kvco halving the step "
        "leaves in place (test_slow_end_kvco_converged_at_its_step)")


def _post_layout_bounds() -> dict:
    spec = yaml.safe_load((BLOCK / "spec" / "spec.yaml").read_text())
    return spec["post_layout_bounds"]


def test_the_bench_follows_every_corner_of_the_specs_sweep():
    """pex_sim refuses a bench that hard-codes what its corners move
    (pex_bench_not_corner_aware), before it simulates anything."""
    sys.path.insert(0, str(REPO / "engine" / "scripts"))
    import check_pex_sim
    import sim_run

    sweep, _ = sim_run.spec_sweep(BLOCK)
    text = BENCH.read_text()
    assert len(sweep) == 31
    passives = ["resistor", "mim_cap"]
    assert check_pex_sim.unaware_tokens(text, sweep, passives) == []
    # and the check does see a level typed in again
    assert check_pex_sim.unaware_tokens(text.replace("{vdd}", "3.3"), sweep,
                                        passives) == ["vdd"]


def test_no_deck_line_carries_a_typical_supply_level():
    """A level left at the typical corner's volts would measure the wrong
    point at a +-10 % supply and still print a number."""
    deck = [ln for ln in BENCH.read_text().splitlines()
            if not ln.lstrip().startswith("*")]
    left = [ln for ln in deck
            if re.search(r"(?<![\d.])(3\.3|3\.0|2\.7|1\.65|1\.35)0*(?!\d)", ln)]
    assert left == []


def test_only_the_typical_fmax_limit_is_scoped_to_typical():
    """The schematic limits hold at every corner but vco_fmax_tt_mhz's, and
    the post-layout ones hold where they do."""
    spec = yaml.safe_load((BLOCK / "spec" / "spec.yaml").read_text())
    pre = {m["name"]: m for m in spec["measures"]}
    for name, bound in _post_layout_bounds().items():
        assert bound.get("corners", "all") == pre[name]["corners"], name
        for side in ("min", "max"):
            assert bound.get(side) == pre[name]["bounds"].get(side), name


_TSX_LINE = re.compile(r'^(\s*set\s+tsx\s*=\s*")([^"]+)(")', re.M)


def _deck_with_slow_step(netlist: Path, tsx: str) -> str:
    """The bench as pex_sim fills it, its slow-end step set to `tsx`."""
    import layoutlib

    text = BENCH.read_text()
    found = list(_TSX_LINE.finditer(text))
    assert len(found) == 2, "expected a fast-end and a slow-end tsx line"
    m = found[1]
    text = text[:m.start(2)] + tsx + text[m.end(2):]
    # spo_ps has its own tests; its two runs would double this test's time
    a = text.index("* --- static phase offset:")
    b = text.index("let kv = ", a)
    text = text[:a] + "let okp = 0\n" + text[b:]
    return text.format(pdk=layoutlib.pdk_root(), extracted=netlist.resolve(),
                       **TYPICAL)


def _kvco(netlist: Path, tsx: str, work: Path) -> float:
    import layoutlib

    deck = work / f"{netlist.name.split('.')[0]}.{tsx}.cir"
    deck.write_text(_deck_with_slow_step(netlist, tsx))
    # a hang guard, not the gate's limit: four runs share the machine here
    out = layoutlib.run_ngspice(deck, cwd=work, timeout=1800)
    m = re.search(r"^vco_kvco_mhz_per_v\s*=\s*(\S+)", out, re.M)
    assert m, f"{deck.name}: no vco_kvco_mhz_per_v in ngspice's output"
    return float(m.group(1))


@pytest.mark.slow
def test_slow_end_kvco_converged_at_its_step(tmp_path):
    """Halving the bench's own slow-end step moves Kvco under CONVERGED_PCT
    on both fixture layouts. At the old 25 ps it moved 3.4 % and 1 %."""
    own = _max_steps()[1]
    half = f"{own / 2 * 1e12:g}p"
    own_s = f"{own * 1e12:g}p"
    nets = []
    for gz in sorted(FIXTURES.glob("*.pex.spice.gz")):
        net = tmp_path / gz.name[:-3]
        net.write_bytes(gzip.decompress(gz.read_bytes()))
        nets.append(net)
    assert len(nets) == 2, f"expected two fixture layouts in {FIXTURES}"
    runs = [(n, s) for n in nets for s in (own_s, half)]
    with ThreadPoolExecutor(max_workers=len(runs)) as pool:
        kv = list(pool.map(lambda r: _kvco(r[0], r[1], tmp_path), runs))
    bad = []
    for i, net in enumerate(nets):
        k_own, k_half = kv[2 * i], kv[2 * i + 1]
        moved = abs(k_own - k_half) / abs(k_half) * 100
        if moved >= CONVERGED_PCT:
            bad.append(f"{net.name}: Kvco {k_own:g} at {own_s}, {k_half:g} "
                       f"at {half}, {moved:.2f} %")
    assert not bad, (f"halving the slow-end step moved Kvco by "
                     f"{CONVERGED_PCT} % or more: " + "; ".join(bad))


# A VCO the frequency window cannot time (issue #703). The slow-end run
# counts rises from 200 ns to 650 ns, so a ring slower than about 4.4 MHz
# there shows fewer than 2 rises. The bench used to print f_lo = 0 then,
# and Kvco = f_hi / 2.7 sat inside its 40-250 MHz/V bound: the run passed
# with a wrong Kvco. The stand-in below is a behavioural VCO with the
# extracted netlist's pins, linear in vctrl from F_LO at 0.3 V to F_HI at
# 3.0 V, with a pump of `up` and `dn` uA and `cc` fF from vco_out to vctrl,
# so ngspice runs the bench's own .control in seconds and no PDK model is
# loaded.
_STAND_IN = """* behavioural pll_analog for the bench's frequency window
.subckt pll_analog vco_out pfd_up pfd_dn pll_en cp_trim0 cp_trim1 vctrl bias_ref vdd vss
rvc vctrl vss 1g
bcp vss vctrl i = ({up}u*v(pfd_up) - {dn}u*v(pfd_dn))/{vdd}
ccp vco_out vctrl {cc}f
rbr bias_ref vss 1meg
bvco vco_out vss v = {vdd}/2 + {vdd}/2*tanh(20*sin(2*3.14159265358979*({flo} + ({fhi} - {flo})*(v(vctrl) - 0.3)/({vdd} - 0.6))*time))
.ends
"""
_PDK_LINE = re.compile(r"^\.(include|lib)\s+'\{pdk\}[^\n]*\n", re.M)


def _stand_in_values(f_lo_hz: float, f_hi_hz: float, work: Path, *,
                     up: float = 20, dn: float = 20, cc: float = 1,
                     vdd: float = 3.3) -> dict:
    import layoutlib

    net = work / f"vco_{f_lo_hz:g}.spice"
    net.write_text(_STAND_IN.format(flo=f"{f_lo_hz:g}", fhi=f"{f_hi_hz:g}",
                                    up=up, dn=dn, cc=cc, vdd=vdd))
    text = _PDK_LINE.sub("", BENCH.read_text())
    assert "{pdk}" not in text, "a PDK line the stand-in deck did not drop"
    deck = work / f"{net.stem}.cir"
    deck.write_text(text.format(extracted=net.resolve(),
                                **{**TYPICAL, "vdd": f"{vdd:g}"}))
    out = layoutlib.run_ngspice(deck, cwd=work, timeout=300)
    return layoutlib.parse_ngspice_prints(out)


def _missing_bounded(values: dict) -> list[str]:
    """The post-layout bounds pex_sim would score measure_missing."""
    return sorted(k for k in _post_layout_bounds() if k.lower() not in values)


@pytest.mark.slow
def test_slow_end_beyond_the_window_prints_no_kvco(tmp_path):
    """Slow end at 2 MHz, a 500 ns period in a 450 ns window: the bench
    prints neither f_lo nor Kvco, so pex_sim refuses on Kvco. f_hi, which
    the window does time, is still printed."""
    v = _stand_in_values(2e6, 300e6, tmp_path)
    assert "vco_kvco_mhz_per_v" not in v, (
        f"Kvco printed from an untimed slow end: {v}")
    assert "vco_f_lo_mhz" not in v
    assert abs(v["vco_f_hi_mhz"] - 300) < 3, v
    assert _missing_bounded(v) == ["vco_kvco_mhz_per_v"]


@pytest.mark.slow
def test_slow_end_with_full_periods_prints_kvco(tmp_path):
    """Slow end at 20 MHz, nine periods in the window: Kvco is printed,
    equals (f_hi - f_lo) / 2.7, and every bounded measure is there."""
    v = _stand_in_values(20e6, 300e6, tmp_path)
    assert abs(v["vco_f_lo_mhz"] - 20) < 0.5, v
    assert abs(v["vco_kvco_mhz_per_v"] - (300 - 20) / 2.7) < 1.5, v
    assert _missing_bounded(v) == []


@pytest.mark.slow
@pytest.mark.parametrize("vdd", [2.97, 3.63])
def test_every_measure_follows_the_supply(tmp_path, vdd):
    """The stand-in's VCO runs from 100 MHz at 0.3 V to 300 MHz at vdd -
    0.3 V and its pump gives 22 and 20 uA at vdd, at any supply. A level
    left at 3.3 V would move the pump by 10 % and miss the range's top."""
    v = _stand_in_values(100e6, 300e6, tmp_path, up=22, dn=20, vdd=vdd)
    assert abs(v["icp_up_code00_ua"] - 22) < 0.05, v
    assert abs(v["icp_dn_code00_ua"] - 20) < 0.05, v
    assert abs(v["vco_f_hi_mhz"] - 300) < 3, v
    assert abs(v["vco_kvco_mhz_per_v"] - 200 / (vdd - 0.6)) < 1.5, v
    assert abs(v["spo_ps"] - 110) < 5, v
    assert _missing_bounded(v) == []


# spo_ps (issue #537): UP and DN high together for 1 ns with 100 ps edges
# carry 1.1 ns of each pump current, so the offset is 1.1 ns times the
# current mismatch over the current that takes the charge out again. The
# VCO's coupling into vctrl must not show in it.
@pytest.mark.slow
@pytest.mark.parametrize("up, dn, want_ps", [(22, 20, 110), (20, 22, -110)])
def test_offset_reads_the_pump_and_not_the_vco(tmp_path, up, dn, want_ps):
    """10 fF from vco_out moves 33 fC in and out of vctrl every period,
    15 times the 2.2 fC the pump leaves there."""
    v = _stand_in_values(100e6, 217e6, tmp_path, up=up, dn=dn, cc=10)
    assert abs(v["spo_ps"] - want_ps) < 5, v


# What the wires of a real layout add: each UP pulse steps the VCO's phase by
# about 0.3 rad, and the loop filter, still discharging after the bench's
# 3 ns kick, draws a current the offset must not count.
_SHIFT_AND_FILTER = """bph 0 ph i = v(pfd_up)/3.3*0.2727m
cph ph 0 1p
rph ph 0 1g
r1 vctrl z 26k
c1 z vss 20p
c2 vctrl vss 2p
.ends"""


@pytest.mark.slow
@pytest.mark.parametrize("f_mid_hz", [120e6, 131e6, 143e6])
def test_offset_holds_when_the_pulses_shift_the_vco(tmp_path, monkeypatch,
                                                    f_mid_hz):
    """At 120 and 131 MHz one of the windows is a whole VCO period longer
    with pulses than without; unscaled, the two read 195 and 188 ps."""
    monkeypatch.setitem(globals(), "_STAND_IN", _STAND_IN
                        .replace("*time))", "*time + v(ph)))")
                        .replace(".ends", _SHIFT_AND_FILTER))
    v = _stand_in_values(20e6, 2 * f_mid_hz - 20e6, tmp_path, up=22, dn=20,
                         cc=10)
    assert abs(v["spo_ps"] - 110) < 10, v


@pytest.mark.slow
def test_dead_pump_prints_no_offset(tmp_path):
    """No DN current: nothing brings the charge back, so there is no
    offset to print and pex_sim refuses on spo_ps."""
    v = _stand_in_values(100e6, 217e6, tmp_path, up=20, dn=0)
    assert "spo_ps" not in v, v
    assert "spo_ps" in _missing_bounded(v)


@pytest.mark.slow
def test_vco_too_slow_for_the_window_prints_no_offset(tmp_path):
    """13 MHz at mid-range, a 77 ns period: no whole period in the 48 ns
    between one pulse pair and the next, so no offset."""
    v = _stand_in_values(6e6, 20e6, tmp_path)
    assert "spo_ps" not in v, v
