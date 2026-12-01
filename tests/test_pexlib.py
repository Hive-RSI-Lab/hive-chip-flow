"""engine/lib/pexlib.py: the second extractor's read of a hardened block's
critical nets (issue #77) - the SPEF, magic netlist and .ext parsers, the
DEF via resistance, the critical-net pick and the comparison. The `slow`
test runs the real magic and OpenRCX on one Metal2 wire.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "lib"))

import calibrate_magic_sidewall  # noqa: E402
import check_timing  # noqa: E402
import checklib  # noqa: E402
import pexlib  # noqa: E402
import pytest  # noqa: E402

SPEF_HEAD = """*SPEF "IEEE 1481-1998"
*DESIGN "t"
*DIVIDER /
*DELIMITER :
*BUS_DELIMITER [ ]
*T_UNIT 1 NS
*C_UNIT 1 PF
*R_UNIT 1 KOHM
*L_UNIT 1 HENRY

*NAME_MAP
*1 a
*2 b\\[0\\]
"""


def spef(nets: dict[str, tuple[float, list[float]]]) -> str:
    """A SPEF with each net's total C (pF) and its *RES segments (kohm)."""
    out = SPEF_HEAD
    for name, (c, rs) in nets.items():
        out += f"\n*D_NET {name} {c}\n*CONN\n*I x:Z O\n*CAP\n1 x:Z {c}\n"
        if rs:
            out += "*RES\n" + "".join(
                f"{i + 1} {name}:{i} {name}:{i + 1} {r}\n"
                for i, r in enumerate(rs))
        out += "*END\n"
    return out


def test_parse_spef_reads_units_and_the_name_map():
    got = pexlib.parse_spef(spef({"*1": (0.012, [0.01, 0.005]),
                                  "*2": (0.003, []),
                                  "plain": (0.0005, [0.1])}))
    assert got["a"] == pytest.approx({"c_ff": 12.0, "r_ohm": 15.0,
                                      "pins": 1})
    # escapes dropped, so the name matches magic's and OpenSTA's
    assert got["b[0]"] == pytest.approx({"c_ff": 3.0, "r_ohm": 0.0,
                                         "pins": 1})
    assert got["plain"] == pytest.approx({"c_ff": 0.5, "r_ohm": 100.0,
                                          "pins": 1})


def test_parse_spef_refuses_an_unknown_unit_and_an_empty_file():
    with pytest.raises(pexlib.PexError, match="C_UNIT"):
        pexlib.parse_spef(spef({"a": (1, [])}).replace("1 PF", "1 XF"))
    with pytest.raises(pexlib.PexError, match="D_NET"):
        pexlib.parse_spef(SPEF_HEAD)


def test_parse_spice_caps_counts_a_coupling_cap_on_both_nets():
    caps = pexlib.parse_spice_caps(
        "* comment C9 a b 1f\nC0 a b 1.5f\nC1 a VSUBS 0.002p\n"
        "C2 b VSUBS 500a\nR0 a b 10\nC3 a b junk\n")
    assert caps["a"] == pytest.approx(3.5)
    assert caps["b"] == pytest.approx(2.0)
    assert caps["VSUBS"] == pytest.approx(2.5)


def test_parse_ext_r_squares_each_metal_class_and_skips_the_rest():
    # three classes: a 1000-ohm/sq diffusion (skipped, >= METAL_RS_MAX), a
    # 90 mohm/sq metal and a 40 mohm/sq one; scale cancels in (P/2)^2/A
    ext = ("tech t\nresistclasses 1000000 90 40\n"
           # 100 x 1 wire in class 1 (P 202, A 100: 102.01 sq), nothing else
           'node "w" 0 1.0 0 0 m2 5 20 100 202 0 0\n'
           # 10 x 2 in class 2 (P 24, A 20: 7.2 sq)
           'node "v" 0 1.0 0 0 m3 0 0 0 0 20 24\n')
    r = pexlib.parse_ext_r(ext)
    assert r["w"] == pytest.approx(0.09 * 102.01)
    assert r["v"] == pytest.approx(0.04 * 7.2)
    with pytest.raises(pexlib.PexError, match="resistclasses"):
        pexlib.parse_ext_r('node "w" 0 1 0 0 m2 0 0\n')


TECH_LEF = """LAYER Via1
  TYPE CUT ;
  RESISTANCE 4.5 ;
END Via1
LAYER Metal2
  TYPE ROUTING ;
  RESISTANCE RPERSQ 0.09 ;
END Metal2
VIA Via1_HV DEFAULT
  RESISTANCE 4.5 ;
  LAYER Via1 ;
END Via1_HV
"""

DEF_VIAS = """VIAS 1 ;
- via1_2x2 + VIARULE Via1_GEN_HH + CUTSIZE 520 520 + LAYERS Metal1 Via1 Metal2
  + CUTSPACING 520 520 + ROWCOL 2 2 ;
END VIAS
NETS 2 ;
- n\\[1\\] ( u0 Z ) ( u1 I ) + USE SIGNAL
  + ROUTED Metal2 ( 0 0 ) ( 100 0 ) Via1_HV
  NEW Metal2 ( 100 0 ) ( 200 0 ) via1_2x2
  NEW Metal2 ( 200 0 ) ( 300 0 ) Via1_HV ;
- m ( u2 Z ) ( u3 I ) + USE SIGNAL
  + ROUTED Metal2 ( 0 0 ) ( 100 0 ) ;
END NETS
"""


def test_def_vias_at_the_tech_lef_resistance():
    vias, cuts = pexlib.lef_via_r(TECH_LEF)
    assert vias == {"Via1_HV": 4.5} and cuts == {"Via1": 4.5}
    r = pexlib.def_via_r(DEF_VIAS, vias, cuts)
    # two named vias, one generated 2 x 2 array (four cuts in parallel)
    assert r["n[1]"] == pytest.approx(4.5 + 4.5 + 4.5 / 4)
    assert r["m"] == 0.0


CRIT_OUT = (f"noise\n{pexlib.CRIT_BEGIN}\n"
            f"{pexlib.CRIT_MARK} max 1.5 a {{b[0]}} \\c\n"
            f"{pexlib.CRIT_MARK} max 2.0 a d\n"
            f"{pexlib.CRIT_MARK} min 0.1 e\n"
            f"{pexlib.CRIT_MARK} min INF unclocked\n"
            f"{pexlib.CRIT_END}\n")


def test_critical_nets_take_each_net_at_its_worst_slack():
    paths = pexlib.parse_critical_paths(CRIT_OUT)
    assert paths[0] == ("max", 1.5, ["a", "b[0]", "\\c"])
    nets = pexlib.critical_nets(paths)
    # setup and hold in turn: a (1.5, also on the 2.0 path), then hold's
    # e; hold has no more, so setup's b[0]/c at 1.5, then d. An
    # unconstrained path names nothing
    assert nets == [("a", 1.5, "setup"), ("e", 0.1, "hold"),
                    ("b[0]", 1.5, "setup"), ("c", 1.5, "setup"),
                    ("d", 2.0, "setup")]
    assert pexlib.critical_nets(paths, 2) == [("a", 1.5, "setup"),
                                              ("e", 0.1, "hold")]


def test_hold_slacks_do_not_crowd_setup_nets_out():
    """Hold slacks sit far below setup ones on a real design; ranked
    together, every one of the 20 nets would come from hold paths."""
    paths = ([("min", 0.5 + 0.01 * i, [f"h{i}"]) for i in range(30)]
             + [("max", 9.8 + 0.1 * i, [f"s{i}"]) for i in range(30)])
    nets = pexlib.critical_nets(paths)
    assert len(nets) == pexlib.CRIT_NETS
    assert [n for n, _, side in nets if side == "setup"] == [
        f"s{i}" for i in range(10)]
    assert [n for n, _, side in nets if side == "hold"] == [
        f"h{i}" for i in range(10)]
    # a net on both sides is taken once, at its first side's slack
    both = pexlib.critical_nets([("max", 9.0, ["x", "y"]),
                                 ("min", 0.2, ["x", "z"])])
    assert [n for n, _, _ in both] == ["x", "z", "y"]


def test_a_cut_short_critical_path_listing_refuses():
    with pytest.raises(pexlib.PexError, match=pexlib.CRIT_END):
        pexlib.parse_critical_paths(CRIT_OUT.split(pexlib.CRIT_END)[0])
    with pytest.raises(pexlib.PexError):
        pexlib.parse_critical_paths("nothing here\n")


def _nets(*names):
    return [(n, 0.5 + i) for i, n in enumerate(names)]


def test_compare_flags_past_both_either_way_round_less_the_pin_offset():
    sp = {"ok": {"c_ff": 10.0, "r_ohm": 100.0},
          "hi_c": {"c_ff": 10.0, "r_ohm": 100.0},
          "rcx_hi": {"c_ff": 10.0, "r_ohm": 100.0, "pins": 3},
          "pinny": {"c_ff": 1.0, "r_ohm": 5.0, "pins": 3},
          "tiny": {"c_ff": 1.0, "r_ohm": 5.0},
          "hi_r": {"c_ff": 10.0, "r_ohm": 100.0},
          "edge_r": {"c_ff": 10.0, "r_ohm": 100.0}}
    mc = {"ok": 11.0, "hi_c": 15.5, "rcx_hi": 7.7, "pinny": 2.9,
          "tiny": 1.9, "hi_r": 10.0, "edge_r": 10.0}
    mr = {"ok": 90.0, "hi_c": 100.0, "rcx_hi": 100.0, "pinny": 5.0,
          "tiny": 12.0, "hi_r": 140.0, "edge_r": 135.0}
    cell = {"rcx_hi": 1.14, "pinny": 1.14, "hi_c": 0.0}
    out = pexlib.compare(_nets(*sp, "gone"), sp, mc, mr, {"hi_r": 15.0},
                         cell)
    rows = {r["net"]: r for r in out["nets"]}
    flagged = {n for n, r in rows.items() if r["c_mismatch"]}
    assert flagged == {"hi_c", "rcx_hi"}, rows
    assert rows["hi_c"]["c_ratio"] == 1.55
    # OpenRCX reading high: magic's 7.7 fF less 1.14 in its cells and
    # 3 pins x 0.02 is 6.5, so 10 against 6.5 is past x1.5 and 1 fF -
    # though only 2.3 fF and 23 % below OpenRCX as magic read it
    assert rows["rcx_hi"]["magic_in_cell_c_ff"] == 1.14
    assert rows["rcx_hi"]["magic_c_less_pins_ff"] == 6.5
    assert rows["rcx_hi"]["c_ratio_less_pins"] == pytest.approx(0.65)
    # 2.9x as read, but 1.7 against 1.0 fF once its cells' 1.14 and the
    # 3 pins are off: inside the floor; tiny is inside it as read
    assert rows["pinny"]["c_ratio"] == 2.9
    assert rows["pinny"]["magic_c_less_pins_ff"] == 1.7
    # with no in-cell figure pinny reads high: a false alarm, not a miss
    bare = pexlib.compare(_nets("pinny"), sp, mc, mr, {})
    assert bare["nets"][0]["c_mismatch"]
    # 140 ohm of wire plus 15 of vias against 100: x1.55, past 40 % and
    # 10 ohm; 135 is not past 40 %; tiny's 12 against 5 is not past 10
    assert {n for n, r in rows.items() if r["r_mismatch"]} == {"hi_r"}
    assert rows["hi_r"]["r_ratio"] == 1.55
    assert out["unmatched"] == ["gone"]
    assert out["c"]["worst_net"] == "pinny" and out["c"]["worst"] == 2.9
    assert out["thresholds"] == {
        "c_tol": 0.5, "r_tol": 0.4, "c_floor_ff": 1.0, "c_pin_ff": 0.02,
        "r_floor_ohm": 10.0}


def test_r_is_judged_less_the_in_cell_pin_r():
    """#625: hive-demo's `_0325_` (aoi211_4 ZN to oai21_4 A1). magic's
    flattened node holds both pin fingers' Metal1, 12.74 ohm of its 18.72;
    with 18 ohm of vias that read x1.58 OpenRCX's 23.22. Less the pins,
    23.98: x1.03."""
    sp = {"_0325_": {"c_ff": 10.0, "r_ohm": 23.22, "pins": 2}}
    nets = _nets("_0325_")
    raw = pexlib.compare(nets, sp, {"_0325_": 12.0}, {"_0325_": 18.72},
                         {"_0325_": 18.0})["nets"][0]
    assert raw["r_mismatch"] and raw["r_ratio"] == pytest.approx(1.581, abs=1e-3)
    row = pexlib.compare(nets, sp, {"_0325_": 12.0}, {"_0325_": 18.72},
                         {"_0325_": 18.0}, {}, {"_0325_": 12.74})["nets"][0]
    assert not row["r_mismatch"]
    assert row["magic_r_ohm"] == 36.72  # as read, kept for the report
    assert row["magic_in_cell_r_ohm"] == 12.74
    assert row["magic_r_less_pins_ohm"] == 23.98
    assert row["r_ratio_less_pins"] == pytest.approx(1.0327, abs=1e-4)
    # the pins never take off more than magic's own wire, nor the vias
    over = pexlib.compare(nets, sp, {"_0325_": 12.0}, {"_0325_": 5.0},
                          {"_0325_": 18.0}, {}, {"_0325_": 12.74})["nets"][0]
    assert over["magic_r_less_pins_ohm"] == 18.0
    # a doubled OpenRCX R is still caught once the pins are off
    sp2 = {"_0325_": {"c_ff": 10.0, "r_ohm": 60.0, "pins": 2}}
    assert pexlib.compare(nets, sp2, {"_0325_": 12.0}, {"_0325_": 18.72},
                          {"_0325_": 18.0}, {},
                          {"_0325_": 12.74})["nets"][0]["r_mismatch"]


def test_cell_pin_r_reads_each_masters_own_ext(tmp_path):
    """Each master's .ext, as magic writes it into the work dir: the pin
    node's metal as squares; a master with no .ext has no figure."""
    (tmp_path / "aoi211_4.ext").write_text(
        "resistclasses 1000000 90\n"
        'node "ZN" 0 0 0 0 m1 0 0 294942 11504\n'
        'node "A1" 0 0 0 0 m1 0 0 0 0\n', encoding="utf-8")
    out = pexlib.cell_pin_r(tmp_path, ["aoi211_4", "gone_1"])
    assert list(out) == ["aoi211_4"]
    assert out["aoi211_4"]["ZN"] == pytest.approx(10.1, abs=0.01)
    assert out["aoi211_4"]["A1"] == 0.0
    r = pexlib.net_cell_c({"u1": "aoi211_4", "u2": "gone_1"},
                          {"n": [("u1", "ZN"), ("u2", "A1")]}, out)
    assert r["n"] == pytest.approx(10.1, abs=0.01)


def test_a_zero_openrcx_figure_is_judged_by_the_floor():
    sp = {"z": {"c_ff": 0.0, "r_ohm": 0.0}, "zt": {"c_ff": 0.0, "r_ohm": 0.0}}
    out = pexlib.compare(_nets("z", "zt"), sp, {"z": 5.0, "zt": 0.5},
                         {"z": 300.0, "zt": 4.0}, {})
    rows = {r["net"]: r for r in out["nets"]}
    assert rows["z"]["c_ratio"] is None
    assert rows["z"]["c_mismatch"] and rows["z"]["r_mismatch"]
    assert not rows["zt"]["c_mismatch"] and not rows["zt"]["r_mismatch"]


def test_compare_unescapes_magic_names():
    sp = {"cnt[3]": {"c_ff": 10.0, "r_ohm": 100.0}}
    out = pexlib.compare([("cnt[3]", 0.5)], sp, {"cnt\\[3\\]": 10.0},
                         {"cnt\\[3\\]": 100.0}, {})
    assert out["unmatched"] == [] and out["nets"][0]["c_ratio"] == 1.0


def test_parse_spef_keeps_ports_and_inductance_out():
    text = (SPEF_HEAD + "\n*PORTS\n*1 I\n*2 O\n"
            "\n*D_NET *1 0.01\n*CONN\n*P *1 I\n*I x:Z O\n*CAP\n"
            "1 *1 0.01\n*RES\n1 *1 x:Z 0.02\n*INDUC\n1 *1 x:Z 5\n*END\n")
    nets = pexlib.parse_spef(text)
    assert set(nets) == {"a"}
    assert nets["a"]["r_ohm"] == pytest.approx(20.0)


def test_halving_one_nets_caps_in_the_spef_flags_it_by_name():
    """#77's check: a SPEF copy with one net's caps halved is flagged by
    name - and the same SPEF unhalved is clean."""
    names = [f"n{i}" for i in range(20)]
    nets = {n: (0.004 + 0.001 * i, [0.02]) for i, n in enumerate(names)}
    magic_c = {n: 1000 * c for n, (c, _) in nets.items()}
    magic_r = {n: 20.0 for n in names}
    crit = _nets(*names)
    clean = pexlib.compare(crit, pexlib.parse_spef(spef(nets)),
                           magic_c, magic_r, {})
    assert check_timing.pex_violations(
        {"corner": "nom_tt_025C_3v30", **clean}, "t", "error") == []
    halved = dict(nets, n7=(nets["n7"][0] / 2, nets["n7"][1]))
    out = pexlib.compare(crit, pexlib.parse_spef(spef(halved)),
                         magic_c, magic_r, {})
    [v] = check_timing.pex_violations(
        {"corner": "nom_tt_025C_3v30", **out}, "t", "error")
    assert v["kind"] == "pex_mismatch" and v["severity"] == "error"
    # 11 fF halved to 5.5 against magic's 11 less its one pin's 0.02 fF
    assert v["refs"] == ["n7"] and "n7 (C x1.9964" in v["msg"], v


# counter8's 57 nets as calibrated magic and OpenRCX read them (#395),
# recorded from one harden: OpenRCX fF, magic fF, the in-cell pin C magic
# reads on its cells extracted alone (#581), pins on the net. The
# slow tests run magic for real; this pins the rule to what it measured.
COUNTER8_C = {
    "_16_": (0.161, 1.394, 1.215, 2), "net15": (0.218, 0.839, 0.664, 2),
    "_22_": (0.401, 1.604, 0.984, 2), "net32": (0.441, 0.728, 0.314, 2),
    "net8": (0.485, 1.392, 0.783, 2), "net2": (0.492, 1.682, 1.049, 2),
    "_01_": (0.629, 1.730, 0.994, 2), "rst_n": (0.639, 0.944, 0.273, 2),
    "_23_": (0.693, 1.918, 1.108, 2), "_06_": (0.696, 1.538, 0.779, 2),
    "rst_n_sync_q1": (0.955, 1.487, 0.526, 2),
    "net5": (1.003, 1.701, 0.650, 2), "_07_": (1.038, 2.057, 0.994, 2),
    "_19_": (1.075, 2.397, 1.078, 2), "net11": (1.208, 2.018, 0.756, 2),
    "uo_out[5]": (1.344, 2.522, 1.098, 3), "net3": (1.349, 2.144, 0.783, 2),
    "net4": (1.395, 2.665, 1.107, 3), "uo_out[6]": (1.472, 2.034, 0.723, 3),
    "_15_": (1.549, 2.337, 0.851, 2), "net13": (1.658, 2.482, 0.687, 2),
    "_02_": (1.677, 2.794, 0.994, 2), "uo_out[2]": (1.749, 2.894, 1.098, 3),
    "uo_out[1]": (1.784, 2.918, 1.098, 3), "_00_": (1.809, 2.559, 0.779, 2),
    "uo_out[3]": (1.819, 3.078, 1.098, 3),
    "uo_out[0]": (1.898, 3.122, 1.098, 3),
    "uo_out[4]": (1.953, 3.065, 1.150, 3),
    "uo_out[7]": (2.038, 3.163, 1.098, 3), "net1": (2.062, 2.943, 1.172, 3),
    "_03_": (2.084, 3.038, 0.779, 2), "_17_": (2.168, 2.924, 0.984, 2),
    "_13_": (2.182, 3.697, 1.248, 3), "_05_": (2.205, 2.860, 0.579, 2),
    "_09_": (2.324, 3.221, 0.816, 2), "net10": (2.491, 3.657, 0.988, 3),
    "_04_": (2.511, 3.519, 0.994, 2), "_21_": (2.789, 3.999, 1.095, 2),
    "_20_": (2.921, 3.872, 0.782, 2), "_14_": (3.318, 5.826, 2.273, 3),
    "_24_": (3.335, 4.409, 1.078, 2), "net7": (3.608, 6.372, 2.390, 6),
    "_08_": (3.651, 4.727, 0.943, 2), "net9": (4.305, 5.197, 0.851, 2),
    "_18_": (4.506, 5.748, 1.108, 2), "net6": (4.656, 5.803, 1.263, 4),
    "net12": (5.484, 6.827, 1.238, 4), "_11_": (7.277, 8.369, 1.196, 3),
    "_12_": (7.829, 10.116, 2.111, 7),
    "clknet_0_clk": (8.424, 10.710, 2.513, 3),
    "_10_": (8.701, 10.370, 2.007, 4), "net16": (9.232, 11.570, 2.597, 7),
    "clk": (9.255, 8.407, 0.375, 2),
    "clknet_1_0__leaf_clk": (9.419, 11.637, 2.682, 7),
    "net14": (9.882, 11.768, 2.141, 6),
    "clknet_1_1__leaf_clk": (18.546, 19.529, 2.467, 6),
    "rst_n_sync_q2": (22.885, 24.162, 2.854, 7)}


def _counter8_flags(scale=1.0, at_least=0.0):
    return [n for n, (rcx, mag, in_cell, pins) in COUNTER8_C.items()
            if rcx >= at_least and pexlib._off(
                max(mag - in_cell - pexlib.C_PIN_FF * pins, 0.0),
                rcx * scale, pexlib.C_TOL, pexlib.C_FLOOR_FF)]


def test_counter8_is_clean_and_its_scaled_spef_is_caught_both_ways():
    """No counter8 net is a mismatch, while OpenRCX's C halved or doubled
    is caught on nearly every net of 2 fF or more - the doubling being
    the one that hides a hold failure."""
    assert _counter8_flags() == []
    big = [n for n, (rcx, *_) in COUNTER8_C.items() if rcx >= 2.0]
    assert len(big) == 29
    assert len(_counter8_flags(0.5, 2.0)) >= 26
    assert len(_counter8_flags(2.0, 2.0)) >= 28
    assert len(_counter8_flags(1.5, 2.0)) >= 15
    # a zero OpenRCX figure: the floor alone judges it
    assert not pexlib._off(0.9, 0.0, pexlib.C_TOL, pexlib.C_FLOOR_FF)
    assert pexlib._off(1.1, 0.0, pexlib.C_TOL, pexlib.C_FLOOR_FF)



# riscv's three nets #581 flagged, from one harden: OpenRCX fF, magic fF,
# in-cell pin C (each cell master extracted alone), pins. Short nets on
# x4 cells, where magic's flat read carries the cell's own pin C.
RISCV_581 = {"_01537_": (1.226, 4.444, 2.827, 2),
             "_02012_": (0.540, 3.666, 2.652, 3),
             "_02015_": (1.551, 4.121, 2.193, 3)}


def test_riscvs_581_nets_are_clean_less_their_in_cell_pin_c():
    """#581: less a flat 0.4 fF a pin all three read 2.5x to 3.7x
    OpenRCX; less what magic reads inside their own cells they agree."""
    sp = {n: {"c_ff": rcx, "r_ohm": 50.0, "pins": pins}
          for n, (rcx, _, _, pins) in RISCV_581.items()}
    mc = {n: mag for n, (_, mag, _, _) in RISCV_581.items()}
    mr = {n: 50.0 for n in RISCV_581}
    cell = {n: inc for n, (_, _, inc, _) in RISCV_581.items()}
    out = pexlib.compare(_nets(*RISCV_581), sp, mc, mr, {}, cell)
    assert [r["net"] for r in out["nets"] if r["c_mismatch"]] == []
    for n, (rcx, mag, _, pins) in RISCV_581.items():
        assert pexlib._off(mag - 0.4 * pins, rcx, pexlib.C_TOL,
                           pexlib.C_FLOOR_FF), n


def test_def_net_pins_reads_masters_and_each_nets_cell_pins():
    text = ("COMPONENTS 3 ;\n"
            "- u1 gf180mcu_fd_sc_mcu7t5v0__nor2_4 + PLACED ( 0 0 ) N ;\n"
            "- cnt\\[3\\] gf180mcu_fd_sc_mcu7t5v0__dffq_1 + PLACED"
            " ( 9 0 ) N ;\n"
            "- u2 gf180mcu_fd_sc_mcu7t5v0__inv_1\n  + PLACED ( 5 0 ) N ;\n"
            "END COMPONENTS\n"
            "NETS 2 ;\n"
            "- n1 ( u1 ZN ) ( cnt\\[3\\] D )\n  ( u2 I ) + USE SIGNAL\n"
            "  + ROUTED Metal2 ( 0 0 ) ( 10 0 ) Via1_HV ;\n"
            "- io ( PIN io ) ( u2 ZN ) + ROUTED Metal1 ( 1 1 ) ( 2 1 ) ;\n"
            "END NETS\n")
    masters, conn = pexlib.def_net_pins(text)
    assert masters == {"u1": "gf180mcu_fd_sc_mcu7t5v0__nor2_4",
                       "cnt[3]": "gf180mcu_fd_sc_mcu7t5v0__dffq_1",
                       "u2": "gf180mcu_fd_sc_mcu7t5v0__inv_1"}
    assert conn == {"n1": [("u1", "ZN"), ("cnt[3]", "D"), ("u2", "I")],
                    "io": [("u2", "ZN")]}
    assert pexlib.def_net_pins("nothing\n") == ({}, {})


def test_net_cell_c_sums_each_pins_in_cell_c_and_misses_count_zero():
    pin_c = pexlib.cell_pin_c({
        "nor2_4": "C0 ZN VSS 2.5f\nC1 A1 ZN 0.3f\n",
        "inv_1": "C0 I VSS 0.4f\n"})
    assert pin_c["nor2_4"]["ZN"] == pytest.approx(2.8)
    masters = {"u1": "nor2_4", "u2": "inv_1", "u3": "unknown"}
    conn = {"n1": [("u1", "ZN"), ("u2", "I")],
            "n2": [("u3", "Z"), ("u2", "ZN")]}
    got = pexlib.net_cell_c(masters, conn, pin_c)
    assert got["n1"] == pytest.approx(3.2) and got["n2"] == 0.0


# ------------------------------------------------------------ real tools

TECH = """tech
  format 35
end

extract
 style ngspice variant (1),(2)
 defaultsidewall allm1 metal1 40.512 -0.053
 defaultsidewall allm2 metal2 46.736 0.289
 variant (2)
 defaultsidewall allm2 metal2 50 0.3
end
"""
CAL = {"Metal2": {"c": 103.67, "offset": 0.233, "pdk_c": 46.736,
                  "pdk_offset": 0.289}}


def test_calibrated_tech_sets_only_the_first_rule_of_each_layer(tmp_path):
    (tmp_path / "pdk.tech").write_text(TECH, encoding="utf-8")
    out = pexlib.calibrated_tech(tmp_path / "pdk.tech",
                                 tmp_path / "cal.tech", CAL)
    text = out.read_text(encoding="utf-8")
    assert " defaultsidewall allm2 metal2 103.67 0.233\n" in text
    assert " defaultsidewall allm2 metal2 50 0.3\n" in text   # variant
    assert " defaultsidewall allm1 metal1 40.512 -0.053\n" in text
    assert text.count("\n") == TECH.count("\n")


def test_calibrated_tech_writes_a_split_tech_whole(tmp_path):
    # magic loads the calibrated copy from the work dir, where it would not
    # find the PDK's include parts (#642), so they go into the copy
    head, ext = TECH.split("\nextract\n")
    (tmp_path / "pdk.tech").write_text(head + "\ninclude pdk-extract\n",
                                       encoding="utf-8")
    (tmp_path / "pdk-extract.tech").write_text("extract\n" + ext,
                                               encoding="utf-8")
    out = pexlib.calibrated_tech(tmp_path / "pdk.tech",
                                 tmp_path / "w.tech", CAL)
    text = out.read_text(encoding="utf-8")
    assert "include" not in text
    (tmp_path / "one.tech").write_text(TECH, encoding="utf-8")
    assert text == pexlib.calibrated_tech(
        tmp_path / "one.tech", tmp_path / "o.tech", CAL).read_text(
            encoding="utf-8")


def test_calibrated_tech_refuses_a_moved_pdk_rule_or_a_missing_one(tmp_path):
    (tmp_path / "pdk.tech").write_text(
        TECH.replace("46.736 0.289", "47 0.289"), encoding="utf-8")
    with pytest.raises(pexlib.PexError, match="re-run"):
        pexlib.calibrated_tech(tmp_path / "pdk.tech", tmp_path / "o", CAL)
    cal3 = {"Metal3": dict(CAL["Metal2"])}
    with pytest.raises(pexlib.PexError, match="allm3 metal3"):
        pexlib.calibrated_tech(tmp_path / "pdk.tech", tmp_path / "o", cal3)
    with pytest.raises(pexlib.PexError, match="cannot read"):
        pexlib.calibrated_tech(tmp_path / "none.tech", tmp_path / "o", CAL)


def test_the_shipped_calibration_fits_the_installed_pdk_tech():
    cal = pexlib.load_sidewall_cal()
    assert sorted(cal) == [f"Metal{i}" for i in range(1, 6)]
    tech = _magic_tech(check_timing._pdk_root())
    if not tech.is_file():
        pytest.skip(f"no gf180mcuD magic tech at {tech}")
    pexlib.calibrated_tech(tech, Path("/dev/null"), cal)


def test_a_broken_calibration_file_refuses(tmp_path):
    bad = tmp_path / "cal.yaml"
    bad.write_text("sidewall:\n  Metal2: {c: 1}\n", encoding="utf-8")
    with pytest.raises(pexlib.PexError, match="sidewall calibration"):
        pexlib.load_sidewall_cal(bad)
    bad.write_text("sidewall: [\n", encoding="utf-8")
    with pytest.raises(pexlib.PexError):
        pexlib.load_sidewall_cal(bad)


def test_magic_script_loads_the_calibrated_tech_first(tmp_path):
    lines = pexlib.magic_script(tmp_path / "t.tlef", [], tmp_path / "d.def",
                                "top", tech=tmp_path / "cal.tech"
                                ).splitlines()
    assert lines[0].startswith("tech load ") and "cal.tech" in lines[0]
    assert lines[1].startswith("lef read ")
    plain = pexlib.magic_script(tmp_path / "t.tlef", [], tmp_path / "d.def",
                                "top")
    assert "tech load" not in plain


def test_magic_script_builds_no_resistor_network(tmp_path):
    """#579: `extract do resistance` is full R extraction since magic
    8.3.597 and stalls on a big die's power nets; parse_ext_r() needs only
    the .ext's area and perimeter, so the script must not ask for it."""
    script = pexlib.magic_script(tmp_path / "t.tlef", [],
                                 tmp_path / "d.def", "top")
    assert "extract do resistance" not in script
    assert "extract do capacitance" in script
    assert "extract do coupling" in script



def test_magic_script_extracts_each_named_cell_alone_after_the_flat(
        tmp_path):
    script = pexlib.magic_script(tmp_path / "t.tlef", [],
                                 tmp_path / "d.def", "top",
                                 cells=["nor2_4", "inv_1"])
    lines = script.splitlines()
    flat = lines.index("ext2spice -o flat.spice")
    assert lines[flat + 1:] == [
        "load nor2_4", "select top cell", "extract all",
        "ext2spice -o cells/nor2_4.spice",
        "load inv_1", "select top cell", "extract all",
        "ext2spice -o cells/inv_1.spice", "quit -noprompt"]
    assert "cells/" not in pexlib.magic_script(
        tmp_path / "t.tlef", [], tmp_path / "d.def", "top")



def _fake_magic(cells_written):
    def run(cmd, cwd, **kwargs):
        d = Path(cwd)
        (d / "flat.spice").write_text("C0 n1 VSS 3f\n", encoding="utf-8")
        (d / "flat.ext").write_text("", encoding="utf-8")
        for c in cells_written:
            (d / "cells" / f"{c}.spice").write_text(
                "C0 ZN VSS 2f\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    return run


def test_extract_reads_each_cell_alone_and_refuses_a_missing_one(tmp_path):
    files = [tmp_path / n for n in ("t.tlef", "c.lef", "d.def")]
    for f in files:
        f.write_text("x", encoding="utf-8")
    args = (Path("eda"), None, files[0], [files[1]], files[2], "top",
            tmp_path / "w", 10)
    old = tmp_path / "w" / "cells"
    old.mkdir(parents=True)
    (old / "inv_1.spice").write_text("C0 I VSS 9f\n", encoding="utf-8")
    two = (args[0], _fake_magic([]), *args[2:])
    assert len(pexlib.extract(*two)) == 2
    caps, _, pin_c = pexlib.extract(args[0], _fake_magic(["nor2_4"]),
                                    *args[2:], cells=["nor2_4"])
    assert caps["n1"] == 3.0 and pin_c["nor2_4"]["ZN"] == 2.0
    assert list(pin_c) == ["nor2_4"]
    # an old run's cell .ext is cleared too, so cell_pin_r() never reads
    # a stale pin R (#625)
    (tmp_path / "w" / "nor2_4.ext").write_text("old", encoding="utf-8")

    pexlib.extract(*two)
    assert (tmp_path / "w" / "nor2_4.ext").is_file()
    with pytest.raises(pexlib.PexError):
        pexlib.extract(args[0], _fake_magic([]), *args[2:], cells=["nor2_4"])
    assert not (tmp_path / "w" / "nor2_4.ext").exists()
    # an old run's netlist is cleared, so a cell magic skipped refuses
    with pytest.raises(pexlib.PexError, match="inv_1"):
        pexlib.extract(args[0], _fake_magic(["nor2_4"]), *args[2:],
                       cells=["nor2_4", "inv_1"])


def _magic_tech(pdk_root: Path) -> Path:
    return pdk_root / "gf180mcuD" / "libs.tech" / "magic" / "gf180mcuD.tech"


def _pdk_m2_ff(pdk_root: Path, width_um: float, length_um: float) -> float:
    """The PDK's own Metal2-to-substrate figure for one isolated wire:
    the magic tech file's first (nominal) style's area and perimeter
    capacitance, aF/um^2 and aF/um, over the wire's area and both
    sides (the ends are noise at 100 um)."""
    text = _magic_tech(pdk_root).read_text(encoding="utf-8")
    area = float(re.search(r"defaultareacap\s+allm2\s+metal2\s+(\S+)",
                           text).group(1))
    per = float(re.search(r"defaultperimeter\s+allm2\s+metal2\s+(\S+)",
                          text).group(1))
    return (area * width_um * length_um + per * 2 * length_um) / 1000


def _wires_def(layer: str, wires: list[tuple[str, float, float]],
               length_um: float) -> str:
    return calibrate_magic_sidewall.wires_def(layer, wires, length_um)


def _one_wire_def(width_um: float, length_um: float) -> str:
    """One min-width Metal2 net, w."""
    return _wires_def("Metal2", [("w", 10.0, width_um)], length_um)


def _gf180_inputs():
    """(PDK root, tech LEF, OpenRCX nom rules, magic tech), or a skip."""
    pdk_root = check_timing._pdk_root()
    pdk = pdk_root / "gf180mcuD"
    tlef = (pdk / "libs.ref" / "gf180mcu_fd_sc_mcu7t5v0" / "techlef"
            / "gf180mcu_fd_sc_mcu7t5v0__nom.tlef")
    rules = pdk / "libs.tech" / "librelane" / "rules.openrcx.gf180mcuD.nom"
    if not (tlef.is_file() and rules.is_file()
            and _magic_tech(pdk_root).is_file()):
        pytest.skip(f"no gf180mcuD tech LEF / OpenRCX rules / magic tech "
                    f"under {pdk}")
    return pdk_root, tlef, rules, _magic_tech(pdk_root)


def _openrcx(d: Path, tlef: Path, rules: Path, def_path: Path) -> dict:
    """OpenRCX on def_path as LibreLane runs it: parse_spef()'s nets."""
    (d / "rcx.tcl").write_text(
        f"read_lef {tlef}\nread_def {def_path}\n"
        "define_process_corner -ext_model_index 0 X\n"
        f"extract_parasitics -ext_model_file {rules} -lef_res\n"
        f"write_spef {d / 'wire.spef'}\nexit\n", encoding="utf-8")
    subprocess.run([str(check_timing.EDA_BIN), "openroad", "-exit",
                    str(d / "rcx.tcl")], cwd=d, capture_output=True,
                   stdin=subprocess.DEVNULL, timeout=300)
    return pexlib.parse_spef((d / "wire.spef").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def m2_wire(tmp_path_factory):
    """A 100 um min-width Metal2 wire, extracted by magic (pexlib, as the
    gate runs it: calibrated) and by OpenRCX (as LibreLane runs it), with
    the PDK's own figure for it."""
    pdk_root, tlef, rules, mtech = _gf180_inputs()
    width, length = 0.28, 100.0
    d = tmp_path_factory.mktemp("m2_wire")
    (d / "wire.def").write_text(_one_wire_def(width, length),
                                encoding="utf-8")
    caps, _ = pexlib.extract(check_timing.EDA_BIN, checklib.run_tool, tlef,
                             [], d / "wire.def", "wire", d / "magic", 300,
                             magic_tech=mtech)
    rcx = _openrcx(d, tlef, rules, d / "wire.def")
    return {"pdk": _pdk_m2_ff(pdk_root, width, length),
            "magic": caps["w"], "rcx": rcx["w"]["c_ff"]}


@pytest.mark.slow
def test_magic_lands_one_metal2_wire_within_10pct_of_the_pdk(m2_wire):
    # measured 7.12 fF against the PDK's 7.08 (#77)
    assert m2_wire["magic"] == pytest.approx(m2_wire["pdk"], rel=0.10), m2_wire


@pytest.mark.slow
@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "#77/#395: OpenRCX's gf180mcuD nom rules put an isolated min-width "
    "Metal2 wire 16 % over the PDK's area+fringe figure (8.23 fF against "
    "7.08) and 14 % over the field solve's 72.0 aF/um (7.20 fF, "
    "engine/reference/magic_sidewall_cal.yaml) - high, so conservative "
    "for setup; strict, so the day the rules agree this turns into a "
    "failure to remove the mark"))
def test_openrcx_lands_one_metal2_wire_within_10pct_of_the_pdk(m2_wire):
    assert m2_wire["rcx"] == pytest.approx(m2_wire["pdk"], rel=0.10), m2_wire


@pytest.mark.slow
def test_openrcx_reads_the_metal2_wire_at_most_25pct_high(m2_wire):
    """The gap the xfail above records, pinned: should OpenRCX's figure
    move further from the PDK's the cross-check's 25 % C tolerance stops
    meaning anything on an isolated wire."""
    assert 1.0 < m2_wire["rcx"] / m2_wire["pdk"] < 1.25, m2_wire


REF_CASES = [(m, c) for m in ("Metal1", "Metal2", "Metal3", "Metal4",
                              "Metal5") for c in ("iso", "s1", "s4")]


@pytest.fixture(scope="module")
def ref_wires(tmp_path_factory):
    """Each REF_CASES layout (a min-width wire alone, or a pair at 1x and
    4x min spacing, 100 um long), extracted by calibrated magic and by
    OpenRCX, against the field solve's figure for it (#395)."""
    pdk_root, tlef, rules, mtech = _gf180_inputs()
    import yaml
    ref = yaml.safe_load(pexlib.SIDEWALL_CAL.read_text(encoding="utf-8")
                         )["reference"]
    length, out = 100.0, {}
    for layer, case in REF_CASES:
        wires = calibrate_magic_sidewall.pair(
            layer, None if case == "iso" else int(case[1:]))
        d = tmp_path_factory.mktemp(f"{layer}_{case}")
        (d / "w.def").write_text(_wires_def(layer, wires, length),
                                 encoding="utf-8")
        caps, _ = pexlib.extract(check_timing.EDA_BIN, checklib.run_tool,
                                 tlef, [], d / "w.def", "wire", d / "magic",
                                 300, magic_tech=mtech)
        rcx = _openrcx(d, tlef, rules, d / "w.def")
        out[layer, case] = {"ref": ref[layer][case]["ctot"] * length / 1000,
                            "magic": caps["a"], "rcx": rcx["a"]["c_ff"]}
    return out


@pytest.mark.slow
@pytest.mark.parametrize("layer,case", REF_CASES)
def test_both_extractors_hold_the_field_solve(ref_wires, layer, case):
    """Calibrated magic lands each case within 12 % of the solve (0.90-
    1.02x measured); OpenRCX reads it 0-30 % high (1.01-1.25x), and so
    the two stay inside pexlib.C_TOL of each other on every case."""
    r = ref_wires[layer, case]
    assert r["magic"] == pytest.approx(r["ref"], rel=0.12), r
    assert 0.95 < r["rcx"] / r["ref"] < 1.30, r
    assert abs(r["magic"] / r["rcx"] - 1) <= pexlib.C_TOL, r
