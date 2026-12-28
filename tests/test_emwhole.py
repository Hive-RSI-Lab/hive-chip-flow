"""engine/lib/emwhole.py and the em_ir gate's `em_net_unsplit` (issue #710):
the taps put into the netlist, the drawn net's cut arrays and narrow lines,
and what each is charged. klayout's Python module draws and traces the
layouts, no magic or ngspice runs, but for the slow tests at the end: the
whole gate on the DAC tile's analog block."""
from __future__ import annotations

import inspect
import re
import sys
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "lib"))

import check_analog_em_ir as gate  # noqa: E402
import checklib  # noqa: E402
import emirlib  # noqa: E402
import emwhole  # noqa: E402
import faults  # noqa: E402
import layoutlib  # noqa: E402

LIM = emirlib.load_limits()

PEX = """\
* extracted
.subckt top in out vdd vss
X0 mid in vss.t0 vss.t1 nfet_03v3 ad=1p pd=2u as=1p
+ ps=2u w=2u l=0.5u
X1 vdd in mid vdd pfet_03v3 w=4u l=0.5u
X2 mid out.t0 vss.t2 ppolyf_u_1k r_width=2u r_length=10u
R0 vss.t0 vss.n0 0.5
R1 vss.t1 vss.n0 0.5
R2 vss.t2 vss.n0 0.5
R3 vss.n0 vss 0.5
R4 out.t0 out 0.5
C0 mid vss 1f
.ends
"""


def _taps(text=PEX):
    return emwhole.tap(text, "top", emirlib.subckt_resistors(text, "top"), LIM)


# --- the netlist -------------------------------------------------------------

def test_every_terminal_on_a_whole_net_gets_its_own_source():
    text, taps = _taps()
    assert taps.nets() == ["in", "mid", "vdd"]          # vss, out are split
    mid = [t for t in taps.taps if t.net == "mid"]
    assert [t.key[0] for t in mid if t.key] == [
        "nfet_03v3", "pfet_03v3", "ppolyf_u_1k"]
    # gates and bulks carry current with no place of their own
    assert all(t.key is None for t in taps.taps if t.net == "in")
    assert [t.key is None for t in taps.taps
            if t.net == "vdd"] == [False, True]
    lines = text.splitlines()
    dev = next(ln for ln in lines if ln.startswith("X0 ")).split()
    src = next(ln for ln in lines if ln.startswith(f"{mid[0].src} ")).split()
    assert src[1] == "mid" and src[2] == dev[1] and src[3] == "0"
    assert dev[3:5] == ["vss.t0", "vss.t1"] and "ps=2u" in dev
    # the wire capacitance of mid sits behind a source of its own
    cap = next(ln for ln in lines if ln.startswith("C0 ")).split()
    assert cap[2:] == ["vss", "1f"]
    src = next(ln for ln in lines if ln.split()[2:3] == [cap[1]]).split()
    assert src[1] == "mid"
    assert [t.key for t in mid if t.src == src[0]] == [None]
    # nothing else of the netlist moves
    kept = [ln for ln in PEX.splitlines() if ln[:1] in "R.*"]
    assert [ln for ln in lines if ln[:1] in "R.*"] == kept


def test_a_diode_on_a_whole_net_is_counted():
    """magic writes a diode as a D card. Its current has no place of its
    own, so it is added to every spot."""
    text, taps = _taps(PEX.replace(
        "C0 mid", "D0 vss.t0 mid diode_nd2ps_03v3 pj=4u area=1p\nC0 mid"))
    dio = next(ln for ln in text.splitlines() if ln.startswith("D0 ")).split()
    assert dio[1] == "vss.t0" and dio[3:] == [
        "diode_nd2ps_03v3", "pj=4u", "area=1p"]
    src = next(ln for ln in text.splitlines()
               if ln.startswith("vemw") and ln.split()[2] == dio[2]).split()
    assert [(t.net, t.key) for t in taps.taps if t.src == src[0]] == [
        ("mid", None)]


def test_a_card_of_an_unknown_kind_is_refused():
    with pytest.raises(emirlib.EmirError, match="has the card B1"):
        _taps(PEX.replace("C0 mid", "B1 mid vss i=1m\nC0 mid"))


def test_a_netlist_with_no_whole_net_is_left_as_it_is():
    split = PEX.replace(".ends", "R5 mid x 1\nR6 in y 1\nR7 vdd z 1\n.ends")
    text, taps = _taps(split)
    assert not taps.taps
    assert text.split() == split.replace("\n+", "").split()


def test_a_terminal_with_no_current_is_refused():
    _text, taps = _taps()
    with pytest.raises(emirlib.EmirError, match="no current for vemw0"):
        taps.currents("xdut", {}.get)


def test_whole_current_is_the_larger_of_in_and_out_at_each_timepoint():
    rows = [(None, np.array([1.0, -1.0])), (None, np.array([2.0, 0.5])),
            (None, np.array([-1.0, 0.0]))]
    assert list(emwhole.whole_current(rows)) == [3.0, 1.0]
    assert float(emwhole.whole_current([(None, 2.0), (None, -3.0)])) == 3.0


def test_plain_bound_is_one_poly_contact():
    assert emwhole.plain_ratio(0.14e-3, LIM) == pytest.approx(1.0)


# --- the drawn net -----------------------------------------------------------

GDS = {"comp": (22, 0), "poly2": (30, 0), "res": (110, 5), "contact": (33, 0),
       "metal1": (34, 0), "via1": (35, 0), "metal2": (36, 0),
       "mim": (75, 0)}
KEY_A = ("nfet_03v3", "ga", frozenset(("mid", "s")), 500, 2000)
KEY_B = ("nfet_03v3", "gb", frozenset(("mid", "t")), 500, 2000)


def _drawn(tmp_path, *shapes, cuts=3, label=None):
    """Two fets, drains on net `mid`: a's at x 0.5-1.5, b's at 10-11, each
    with a column of `cuts` contacts under its own metal1 pad. `shapes`
    (layer, box um) are the wiring between the pads; `label` (x, y um) is
    where the net's name is on metal1."""
    import klayout.db as kdb

    ly = kdb.Layout()
    ly.dbu = 0.001
    top = ly.create_cell("top")

    def box(layer, *um):
        top.shapes(ly.layer(*GDS[layer])).insert(kdb.DBox(*um))

    for x, side in ((0.0, 1), (11.5, -1)):          # gate edge, drain side
        def span(a, b):
            return sorted((x + side * a, x + side * b))
        for layer, a, b, y0, y1 in (("comp", -1.5, 1.5, 0, 2),
                                    ("poly2", -.5, 0, -.3, 2.3),
                                    ("metal1", .4, 1.4, 0, 2)):
            lo, hi = span(a, b)
            box(layer, lo, y0, hi, y1)
        for k in range(cuts):
            cx, cy = x + side * 0.9, 0.4 + 0.5 * k
            box("contact", cx - .11, cy - .11, cx + .11, cy + .11)
    for layer, um in shapes:
        box(layer, *um)
    if label:
        top.shapes(ly.layer(34, 10)).insert(kdb.DText("MID", *label))
    path = tmp_path / "top.gds"
    ly.write(str(path))
    ext = ("scale 1000 1 0.5\n"
           'device msubckt nfet_03v3 -100 0 -99 1 l=100 w=400 "vss" "ga" 200 0'
           ' "s" 400 0 "mid" 400 0\n'
           'device msubckt nfet_03v3 2300 0 2301 1 l=100 w=400 "vss" "gb"'
           ' 200 0 "mid" 400 0 "t" 400 0\n')
    return emwhole.Tracer(path, "top", ext, "mid 100 100 m1\n", LIM)


def _judge(tracer, i, weights=None, back=None):
    """`i` in at a's drain and out at b's (or `back`)."""
    rows = [(emwhole.Tap("mid", "vemw0", KEY_A), i),
            (emwhole.Tap("mid", "vemw1", KEY_B), -i if back is None else back)]
    amps = emwhole.stat(emwhole.whole_current(rows), weights, LIM)
    spots = tracer.spots("mid", {KEY_A: 1, KEY_B: 1}, amps)
    return emwhole.judge(rows, spots, weights, LIM)


def _over(rated):
    return [(s.layer, s.cuts, s.width_um) for r, _i, s in rated if r > 1]


WIDE = ("metal1", (1.0, 0.5, 10.5, 1.5))


def test_a_wide_wire_and_enough_cuts_pass(tmp_path):
    rated = _judge(_drawn(tmp_path, WIDE), 0.5e-3)
    assert not _over(rated)
    ratio, amps, spot = rated[0]
    assert spot.layer == "contact_comp" and spot.cuts == 3
    assert ratio == pytest.approx(0.5 / (3 * 0.18)) and amps == 0.5e-3


def test_a_neck_in_the_wire_is_found_at_its_width(tmp_path):
    t = _drawn(tmp_path, ("metal1", (1, .5, 5, 1.5)),
               ("metal1", (5, .8, 6, 1.2)), ("metal1", (6, .5, 10.5, 1.5)))
    assert not _over(_judge(t, 0.26e-3))              # 0.4 um takes 0.268 mA
    rated = _judge(t, 0.3e-3)
    assert _over(rated) == [("metal1", None, 0.4)]
    assert rated[0][0] == pytest.approx(0.3 / (0.4 * 0.67))
    assert rated[0][2].box[1] == 0.8 and rated[0][2].box[3] == 1.2


def test_a_neck_at_a_shared_corner_is_found(tmp_path):
    """Two 1 um wires that overlap in a 0.2 um square at their corners: no
    upright or level line there is that short."""
    t = _drawn(tmp_path, ("metal1", (1, .5, 5.2, 1.5)),
               ("metal1", (5, 1.3, 9, 2.3)), ("metal1", (8, .5, 10.5, 2.3)))
    over = _over(_judge(t, 0.25e-3))
    assert over and min(w for _l, _c, w in over) <= 0.2 * 2 ** .5 + 1e-3


def test_a_thin_stub_off_the_current_path_is_not_charged(tmp_path):
    t = _drawn(tmp_path, WIDE, ("metal1", (5, 1.4, 5.3, 6)))
    assert not _over(_judge(t, 0.5e-3))


def test_a_single_via_in_series_is_found(tmp_path):
    left, right = ("metal1", (1, .5, 4, 1.5)), ("metal1", (7, .5, 10.5, 1.5))
    m2 = ("metal2", (3, .5, 8, 1.5))
    one = [("via1", (3.4, .87, 3.66, 1.13))]
    two = [("via1", (7.3, y, 7.56, y + .26)) for y in (.6, 1.12)]
    t = _drawn(tmp_path, left, right, m2, *one, *two)
    assert not _over(_judge(t, 0.17e-3))
    rated = _judge(t, 0.3e-3)
    assert _over(rated) == [("via1", 1, None)]
    assert rated[0][0] == pytest.approx(0.3 / 0.18)


def test_a_current_with_no_place_is_added_to_every_spot(tmp_path):
    """0.1 mA between a and b fits the 0.4 um neck; a diode's 0.3 mA beside
    it does not, whichever way it flows."""
    t = _drawn(tmp_path, ("metal1", (1, .5, 5, 1.5)),
               ("metal1", (5, .8, 6, 1.2)), ("metal1", (6, .5, 10.5, 1.5)),
               label=(3, 1))
    i, placed = 0.1e-3, {KEY_A: 1, KEY_B: 1}
    rows = [(emwhole.Tap("mid", "vemw0", KEY_A), i),
            (emwhole.Tap("mid", "vemw1", KEY_B), -i)]
    for loose, over in ((0.0, False), (0.3e-3, True), (-0.3e-3, True)):
        have = [*rows, (emwhole.Tap("mid", "vemw2", None), loose)]
        amps = emwhole.stat(emwhole.whole_current(have), None, LIM)
        rated = emwhole.judge(have, t.spots("mid", placed, amps), None, LIM)
        assert (("metal1", None, 0.4) in _over(rated)) is over, loose
        if over:
            assert rated[0][1] == pytest.approx(0.4e-3)


@pytest.mark.parametrize("name", ["ndif", "mvndif", "mvpdif", "mvndc"])
def test_a_net_magic_places_on_diffusion_is_found(tmp_path, name):
    t = _drawn(tmp_path, WIDE)
    t.nodes["mid"] = (1.2, 0.2, name)            # a's drain
    assert t.spots("mid", {KEY_A: 1, KEY_B: 1}, 1e-3)


def test_a_loop_is_charged_with_the_whole_current(tmp_path):
    """Two single vias far apart each side: how the two paths share is not
    worked out, so each is taken to carry it all."""
    left, right = ("metal1", (1, -3, 4, 5)), ("metal1", (7, -3, 10.5, 5))
    arms = [s for y in (-2, 4) for s in (
        ("metal2", (3, y - .5, 8, y + .5)),
        ("via1", (3.4, y - .13, 3.66, y + .13)),
        ("via1", (7.4, y - .13, 7.66, y + .13)))]
    rated = _judge(_drawn(tmp_path, left, right, *arms), 0.3e-3)
    assert _over(rated) == [("via1", 1, None)] * 4
    assert all(s.sides is None for r, _i, s in rated if r > 1)


def test_the_net_pin_takes_what_the_terminals_leave(tmp_path):
    """b takes a third of what a puts in, the rest leaves by the pin: a's
    contacts and the neck between are held to a's current."""
    t = _drawn(tmp_path, ("metal1", (1, .5, 5, 1.5)),
               ("metal1", (5, .8, 6, 1.2)), ("metal1", (6, .5, 10.5, 1.5)))
    rated = _judge(t, 0.3e-3, back=-0.1e-3)
    assert _over(rated) == [("metal1", None, 0.4)]
    assert rated[0][1] == pytest.approx(0.3e-3)


def test_a_spot_is_charged_with_the_side_the_label_is_not_on(tmp_path):
    """a puts in 0.5 mA and b takes 0.02 mA: the rest leaves by the pin.
    Past the pin, b's single contact and the 0.4 um neck before it carry
    b's current only; with the pin at b's end the neck carries a's."""
    neck = (("metal1", (1, .5, 5, 1.5)), ("metal1", (5, .8, 6, 1.2)),
            ("metal1", (6, .5, 10.5, 1.5)))
    at_a = _drawn(tmp_path, *neck, label=(3, 1))
    assert not _over(_judge(at_a, 0.5e-3, back=-0.02e-3))
    for label in ((8, 1), (5.5, 1), None):    # past it, in it, no label
        t = _drawn(tmp_path, *neck, label=label)
        assert ("metal1", None, 0.4) in _over(
            _judge(t, 0.5e-3, back=-0.02e-3)), label
    # current past the pin is still charged
    assert ("metal1", None, 0.4) in _over(_judge(at_a, 0.0, back=-0.5e-3))


def test_a_transient_is_held_to_the_pulsed_rules(tmp_path):
    t = _drawn(tmp_path, ("metal1", (1, .5, 5, 1.5)),
               ("metal1", (5, .8, 6, 1.2)), ("metal1", (6, .5, 10.5, 1.5)))
    time = np.linspace(0, 1e-6, 2001)
    w = emirlib.trapezoid_weights(time)
    pulse = np.where(time < 0.05e-6, 1.0, 0.0)
    assert not _over(_judge(t, 0.1e-3 * pulse, w))
    assert _over(_judge(t, 5e-3 * pulse, w))


def test_what_cannot_be_followed_is_refused(tmp_path):
    t = _drawn(tmp_path, WIDE)
    with pytest.raises(emirlib.EmirError, match="has 2 nfet_03v3"):
        t.spots("mid", {KEY_A: 2, KEY_B: 1}, 1e-3)
    with pytest.raises(emirlib.EmirError, match="no place on a wire"):
        t.spots("nowhere", {}, 1e-3)
    cut = _drawn(tmp_path, ("metal1", (1, .5, 4, 1.5)))     # b is not joined
    with pytest.raises(emirlib.EmirError, match="touches 0 pieces"):
        cut.spots("mid", {KEY_A: 1, KEY_B: 1}, 1e-3)


# --- the gate ----------------------------------------------------------------

def _gate(tracer, i, weights=None):
    rows = {"mid": [(emwhole.Tap("mid", "vemw0", KEY_A), i),
                    (emwhole.Tap("mid", "vemw1", KEY_B), -i)],
            "in": [(emwhole.Tap("in", "vemw2", None), 1e-12 * i)]}
    return gate.check_unsplit("ff", rows, lambda: tracer, LIM, "x.gds", "top",
                              weights)


def test_the_finding_names_the_net_its_current_and_the_spot(tmp_path):
    t = _drawn(tmp_path, ("metal1", (1, .5, 5, 1.5)),
               ("metal1", (5, .8, 6, 1.2)), ("metal1", (6, .5, 10.5, 1.5)))
    v, facts = _gate(t, 0.3e-3)
    assert len(v) == 1
    text = str(v[0])
    assert "em_net_unsplit" in text and "net mid @ ff" in text
    assert "0.3 mA" in text and "0.4 um wide metal1" in text
    assert [(f["net"], f["traced"]) for f in facts] == [("mid", True)]


def test_a_net_inside_the_plain_bound_passes_without_the_layout():
    v, facts = _gate(None, 0.1e-3)
    assert not v and facts == [{"net": "mid", "mA": 0.1, "traced": False,
                                "ratio": pytest.approx(0.1 / 0.14, abs=1e-4)}]


def test_a_net_that_cannot_be_followed_is_a_finding(tmp_path):
    t = _drawn(tmp_path, ("metal1", (1, .5, 4, 1.5)))
    v, facts = _gate(t, 0.3e-3)
    assert len(v) == 1 and "cannot be followed on the GDS" in str(v[0])
    assert "touches 0 pieces" in facts[0]["untraced"]


# --- the wires of a split net, at their drawn width (issue #780) -------------

PADS = {"mid.t0": (.9, 1.0), "mid.t1": (10.6, 1.0)}


def _wires(tracer, i, weights=None, extra=(), **at):
    """`i` goes in at a's drain, and out at b's with what the `extra` nodes
    [(node, A in)], placed at `at[name]` (um), bring."""
    amps = {"mid.t0": i, "mid.t1": -i - sum(a for _n, a in extra),
            **{f"mid.{n}": a for n, a in extra}}
    # one ohm from each node to a point that carries nothing of its own
    res = [(n, "mid.n99", 1.0) for n in amps]
    volts = {**amps, "mid.n99": 0.0 * i}
    rnodes = {**PADS, "mid.n99": (.9, 1.0),
              **{f"mid.{n}": xy for n, xy in at.items()}}
    res.append(("in.t0", "in", 1.0))
    volts.update({"in.t0": 1e-12 * i, "in": 0.0 * i})
    return gate.check_drawn_wires("ff", res, volts, rnodes, lambda: tracer,
                                  LIM, "x.gds", "top", weights)


NECK = (("metal1", (1, .5, 5, 1.5)), ("metal1", (5, .8, 6, 1.2)),
        ("metal1", (6, .5, 10.5, 1.5)))


def test_a_split_nets_thin_wire_is_named_at_its_drawn_width(tmp_path):
    t = _drawn(tmp_path, *NECK)
    v, facts = _wires(t, 0.26e-3)                     # 0.4 um takes 0.268 mA
    assert not v and facts[0]["traced"] and facts[0]["ratio"] is None
    v, _facts = _wires(t, 0.3e-3)
    assert [(x["kind"], x["net"], x["layer"], x["width_um"]) for x in v] == [
        ("em_wire_over", "mid", "metal1", 0.4)]
    assert v[0]["ratio"] == pytest.approx(0.3 / 0.268, abs=1e-3)
    assert v[0]["box_um"][1] == 0.8 and v[0]["box_um"][3] == 1.2
    assert [s["width_um"] for s in v[0]["spots"]] == [0.4]
    assert "mid @ ff" in str(v[0])


def test_a_split_nets_wire_on_a_loop_takes_the_whole_current(tmp_path):
    """A strap over the neck, and a thin ring hung on a wide wire by one
    stub: how a loop shares its current is not worked out, so both are
    refused, and the message says why and does not ask for a strap."""
    strap = [("metal2", (3, .4, 8, 1.6))] + [
        ("via1", (x - .13, y - .13, x + .13, y + .13))
        for x in (3.4, 4.0, 7.0, 7.6) for y in (.75, 1.27)]
    ring = [("metal1", box) for box in (
        (5, 1.5, 5.3, 4), (3, 4, 8, 4.3), (3, 7, 8, 7.3), (3, 4, 3.3, 7.3),
        (7.7, 4, 8, 7.3))]
    for name, shapes, um in (("strap", (*NECK, *strap), 0.4),
                             ("ring", (WIDE, *ring), 0.3)):
        (tmp_path / name).mkdir()
        v, _facts = _wires(_drawn(tmp_path / name, *shapes), 0.3e-3)
        assert [(x["kind"], x["width_um"]) for x in v] == [
            ("em_wire_over", um)], name
        assert "it is on a loop" in str(v[0]) and "strap" not in str(v[0])


def test_a_name_on_two_pieces_of_metal_is_refused(tmp_path):
    """magic makes one net of two pieces with one name. Only one of them
    would be measured, and a device with no place may be on the other."""
    piece = ("metal1", (3, 4, 8, 4.23))
    v, _facts = _wires(_drawn(tmp_path, WIDE, piece, label=(3, 1)), 0.3e-3)
    assert not v
    t = _drawn(tmp_path, WIDE, piece, label=(5, 4.1))
    v, facts = _wires(t, 0.3e-3)
    assert [x["kind"] for x in v] == ["em_wire_over"]
    assert "not joined to the rest of the net" in facts[0]["untraced"]
    v, _facts = _gate(t, 0.3e-3)
    assert [x["kind"] for x in v] == ["em_net_unsplit"]


def test_a_split_nets_cuts_are_left_to_em_cut_over(tmp_path):
    """magic writes a resistor per cut array of a split net, and that rule
    takes the current of each."""
    t = _drawn(tmp_path, WIDE, cuts=1)
    assert _over(_judge(t, 0.3e-3)) and not _wires(t, 0.3e-3)[0]


def _charged(t, **at):
    """Ratios over 1 with 0.1 mA in at n1, 0.1 out at n2 and 0.2 across."""
    v, _facts = _wires(t, 0.2e-3, extra=[("n1", 1e-4), ("n2", -1e-4)], **at)
    return [x["ratio"] for x in v]


def test_a_node_is_charged_on_its_own_side_of_a_line(tmp_path):
    """The current of a wire's capacitance goes in where magic puts it: what
    comes and goes at b's end never crosses the neck (0.268 mA)."""
    t = _drawn(tmp_path, *NECK)
    over = [pytest.approx(0.3 / 0.268, abs=1e-3)]
    assert _charged(t, n1=(7, 1), n2=(8, 1)) == []
    assert _charged(t, n1=(8, 1), n2=(2, 1)) == []
    assert _charged(t, n1=(2, 1), n2=(8, 1)) == over
    # a wire point off the drawing may be on either side
    assert _charged(t, n1=(5.5, 9), n2=(8, 1)) == over


def test_a_node_on_two_layers_the_line_parts_adds_its_size(tmp_path):
    """metal2 of the net runs back over the neck from b's end. A node at x 2
    is on it or on the metal1 under it, and magic does not say which."""
    back = [("metal2", (1.8, .4, 8, 1.6)), ("via1", (7, .87, 7.26, 1.13))]
    t = _drawn(tmp_path, *NECK, *back)
    assert _charged(t, n1=(8.5, 1), n2=(9, 1)) == []
    assert _charged(t, n1=(2, 1), n2=(8.5, 1)) == [
        pytest.approx(0.3 / 0.268, abs=1e-3)]


def test_a_drain_on_the_edge_of_its_own_gate_is_not_lost(tmp_path):
    """magic puts b's drain on its gate's edge. With both on this net, the
    gate fed by a strap from before the neck, the drain's current must not
    be taken to come in at the gate."""
    gate_strap = (("poly2", (11.5, 2.2, 12, 4.2)),
                  ("poly2", (11.3, 4, 12.2, 5)),
                  ("contact", (11.64, 4.39, 11.86, 4.61)),
                  ("metal1", (3, 4, 12.2, 5.2)), ("metal1", (3, .5, 4.5, 5.2)))
    t = _drawn(tmp_path, *NECK, *gate_strap)
    rnodes = {**PADS, "mid.t1": (11.5, 1.0)}
    layers = [n[0] for n, _pt in t.node_places("mid", rnodes)["mid.t1"]]
    assert sorted(layers) == ["poly", "sd"]
    v, _facts = _wires(t, 0.5e-3, t1=(11.5, 1.0))
    assert [(x["width_um"], x["ratio"]) for x in v] == [
        (0.4, pytest.approx(0.5 / 0.268, abs=1e-3))]


@pytest.mark.parametrize("shapes", [
    # two wires that meet along 0.3 um of an upright, or a level, edge
    [(1, .5, 5, 8), (5, -6, 10.5, .8)],
    [(1, .5, 5.3, 3), (5, 3, 10.5, 6), (9.9, .5, 10.5, 6)]])
def test_a_neck_between_corners_in_line_is_found(tmp_path, shapes):
    t = _drawn(tmp_path, *(("metal1", box) for box in shapes))
    v, _facts = _wires(t, 0.25e-3)
    assert [(x["width_um"], x["ratio"]) for x in v] == [
        (0.3, pytest.approx(0.25 / 0.201, abs=1e-3))]


def test_a_via_on_a_slanted_line_is_charged_to_either_side(tmp_path):
    """A 0.38 um wide pad whose 0.4 um via pad sticks out of it: a line
    between two of its inside corners runs through the via. A pad that
    carries nothing passes; what leaves at its end crosses the line."""
    pad = (("metal2", (7.6, .6, 8.4, 6.4)),
           ("via1", (7.87, .87, 8.13, 1.13)),
           ("metal1", (7.3, 5.81, 8.7, 6.19)),
           ("metal1", (7.8, 5.8, 8.2, 6.2)),
           ("via1", (7.87, 5.87, 8.13, 6.13)))
    t = _drawn(tmp_path, WIDE, *pad)
    v, facts = _wires(t, 0.5e-3)
    assert not v and facts[0]["traced"]
    for x in (7.4, 8.6):
        v, _facts = _wires(t, 0.5e-3, extra=[("n1", -0.45e-3)], n1=(x, 6))
        slant = [s for s in v[0]["spots"] if s["width_um"] > 0.5]
        assert slant and all(s["mA"] == 0.45 for s in slant)


# two metal1 wires that meet along 0.3 um at x 5: a neck of 0.201 mA
BUTT = (("metal1", (1, .5, 5, 8)), ("metal1", (5, -6, 10.5, .8)))


@pytest.mark.parametrize("dx", [-.01, 0, .005, .01, .02])
def test_a_via_over_a_neck_may_land_on_either_side(tmp_path, dx):
    """0.13 mA from a's end and 0.18 mA by a via on the neck line, whose cut
    may hand on its current before the line or after it."""
    x = 5 + dx
    t = _drawn(tmp_path, *BUTT, ("via1", (x - .13, .52, x + .13, .78)),
               ("metal2", (4.5, .3, 9, 1)))
    v, _facts = _wires(t, .13e-3, extra=[("n1", .18e-3)], n1=(5.6, .9))
    assert [(x["width_um"], x["ratio"]) for x in v] == [
        (0.3, pytest.approx(0.31 / 0.201, abs=1e-3))]


@pytest.mark.parametrize("x", [4.98, 4.99, 5, 5.01])
@pytest.mark.parametrize("i, at_node", [(.15e-3, .1e-3), (.25e-3, -.1e-3)])
def test_a_node_on_a_neck_line_may_be_on_either_side(
        tmp_path, x, i, at_node):
    t = _drawn(tmp_path, *BUTT)
    v, _facts = _wires(t, i, extra=[("n1", at_node)], n1=(x, .65))
    assert [x["ratio"] for x in v] == [pytest.approx(0.25 / 0.201, abs=1e-3)]


def test_a_track_that_ends_on_a_via_pair_takes_its_own_current(tmp_path):
    """A 0.4 um metal1 track with 0.05 mA of its own ends on two vias to a
    wide metal2 that carries 1 mA from a's drain to the label. A line
    between the vias has half of metal2's nodes on its one side; the pin's
    current is on that side too, and only the track's crosses."""
    t = _drawn(tmp_path,
               ("metal1", (.4, 0, 3, 2)), ("metal1", (9, 0, 11.1, 2)),
               *(("via1", (x + .5 * k, .4 + .5 * j,
                           x + .26 + .5 * k, .66 + .5 * j))
                 for x in (1.6, 9.2) for k in range(3) for j in range(3)),
               ("metal2", (1.4, 0, 10.6, 2)),
               ("metal2", (5.8, .4, 6.2, 5)), ("metal1", (5.8, 3, 6.2, 9)),
               ("via1", (5.87, 3.87, 6.13, 4.13)),
               ("via1", (5.87, 4.39, 6.13, 4.65)), label=(10.6, 1))
    rnodes = {"mid.t0": (.9, 1.0), "mid.n1": (6, 8.5), "mid.n99": (.9, 1)}
    volts = {"mid.t0": 1e-3, "mid.n1": 5e-5, "mid.n99": 0.0,
             "mid": -1.05e-3}
    res = [("mid.t0", "mid.n99", 1.0), ("mid.n1", "mid.n99", 1.0),
           ("mid", "mid.n99", 1.0)]
    v, facts = gate.check_drawn_wires("ff", res, volts, rnodes, lambda: t,
                                      LIM, "x.gds", "top")
    assert not v and facts[0]["traced"]


def test_many_cut_arrays_on_one_line_are_followed_at_once(tmp_path):
    """A line that touches 40 cuts, each to a wire of its own."""
    comb = [s for k in range(40) for s in (
        ("via1", (4.87, 2 + k, 5.13, 2.26 + k)),
        ("metal2", (4.8, 1.9 + k, 9, 2.36 + k)))]
    t = _drawn(tmp_path, ("metal1", (1, .5, 5, 43)),
               ("metal1", (5, 1.5, 11, 44)), *comb)
    net = t.spots("mid", {KEY_A: 1, KEY_B: 1}, 60e-3)
    assert any(len(s.either) == 40 for s in net)


def test_two_joined_cuts_on_one_line_are_a_loop(tmp_path):
    """A line that touches two cuts, which metal2 joins past the strip. What
    metal2 takes in at one and gives back at the other sums to nothing, yet
    it can cross the line between them."""
    strip = ("metal1", (0, 0, 1.4, 12))
    cuts = [("via1", (.1, 5.87, .36, 6.13)), ("via1", (.96, 6.12, 1.22, 6.38))]
    legs = [("metal2", (-3, -9, .45, 8)), ("metal2", (.87, -9, 4.3, 8))]
    pin = [("metal1", (0, 0, 1.4, .1))]
    at = {"n1": (-2, 7), "n2": (3, 7)}

    def between(*more):
        t = _drawn(tmp_path, strip, *cuts, *legs, *pin, *more)
        places = t.node_places("mid", {f"mid.{n}": p for n, p in at.items()})
        spots = t.spots("mid", {}, 2e-3, places)
        return [s.sides is None for s in spots if s.layer == "metal1"
                and s.box[1] <= 6.125 <= s.box[3] and not s.cuts]

    joined = between(("metal2", (-3, -11, 4.3, -8.9)))
    assert joined and any(joined)
    apart = between()
    assert not any(apart)


def test_a_mim_terminal_stays_on_its_metal(tmp_path):
    """magic puts a device terminal on the edge of its poly or diffusion. A
    MIM capacitor's plates are metal, whatever poly of the net is below."""
    shapes = (*NECK, ("metal2", (7, .4, 9, 1.6)),
              ("via1", (7.87, .87, 8.13, 1.13)),
              ("contact", (7.39, .89, 7.61, 1.11)),
              ("poly2", (7.2, .6, 8.6, 1.4)))
    at = {"mid.t5": (8.6, 1.4), "mid.n5": (8.6, 1.4)}

    def layers(*more):
        places = _drawn(tmp_path, *shapes, *more).node_places("mid", at)
        return {n: sorted(p[0][0] for p in v) for n, v in places.items()}

    every = ["metal1", "metal2", "poly"]
    assert layers() == {"mid.t5": ["poly"], "mid.n5": every}
    assert layers(("mim", (8, 0, 9, 2))) == {"mid.t5": every, "mid.n5": every}


def test_a_mos_bulk_hands_its_current_on_through_its_resistors(tmp_path):
    """magic puts a bulk terminal at the gate, where the net has no metal.
    What it takes goes in where its resistors meet the drawn net."""
    t = _drawn(tmp_path, *NECK)
    rnodes = {**PADS, "mid.t2": (5.5, 9), "mid.t3": (5.5, 9.5)}

    def wires(end, ma):
        # 0.1 mA goes in at t2, on through t3 to `end`
        res = [("mid.t0", "mid.t1", 1.0), ("mid.t2", "mid.t3", 1e3),
               ("mid.t3", end, 1e3)]
        volts = {"mid.t0": ma * 1e-3, "mid.t1": 0.0}
        volts["mid.t3"] = volts[end] + 0.1
        volts["mid.t2"] = volts[end] + 0.2
        return gate.check_drawn_wires("ff", res, volts, rnodes, lambda: t,
                                      LIM, "x.gds", "top")

    # at t1's end what the bulk brings never crosses the neck
    v, facts = wires("mid.t1", 0.2)
    assert not v and facts[0]["mA"] == pytest.approx(0.3)
    assert facts[0]["ratio"] == pytest.approx(0.2 / 0.268, abs=1e-3)
    # at t0's end it does, with 0.2 mA of t0's own
    v, facts = wires("mid.t0", 0.3)
    assert facts[0]["mA"] == pytest.approx(0.3)
    assert [x["ratio"] for x in v] == [pytest.approx(0.3 / 0.268, abs=1e-3)]


def test_a_split_net_in_the_plain_bound_passes_without_the_layout():
    v, facts = _wires(None, 0.1e-3)
    assert not v and [(f["net"], f["traced"]) for f in facts] == [
        ("mid", False)]
    assert facts[0]["ratio"] == pytest.approx(0.1 / (0.23 * 0.67), abs=1e-3)


def test_a_split_net_that_cannot_be_measured_is_a_finding(tmp_path):
    t = _drawn(tmp_path, ("metal1", (1, .5, 4, 1.5)))
    t.nodes["mid"] = (50, 50, t.nodes["mid"][2])
    v, facts = _wires(t, 0.3e-3)
    assert [x["kind"] for x in v] == ["em_wire_over"]
    assert "cannot be measured on the GDS" in str(v[0])
    assert "nothing is drawn at (50, 50)" in facts[0]["untraced"]


# --- which net each cut is drawn on ------------------------------------------

def _named(t, **at):
    """`t` with more names in magic's .nodes file, at `at[name]` (um)."""
    for name, (x, y) in at.items():
        t.nodes[name] = (x, y, t.nodes["mid"][2])
    return t


def _arrays(t, tmp_path, layer):
    return emirlib.cut_clusters(tmp_path / "top.gds", "top", LIM,
                                t.drawn_cuts())[GDS[layer]]


def _via1(x, y):
    return ("via1", (x - .13, y - .13, x + .13, y + .13))


# mid's metal1 wire with a via1 up to metal2, and clkb's metal1 with its own
# via1 0.24 um from it, up to a second metal2
CLKB = (WIDE, _via1(5, 1.2), ("metal2", (4.6, .8, 5.2, 1.45)),
        ("metal1", (4.7, 1.55, 6, 1.95)), _via1(5, 1.75),
        ("metal2", (4.6, 1.55, 6, 1.95)))


def test_each_cut_array_is_of_one_net_and_names_it(tmp_path):
    t = _named(_drawn(tmp_path, *CLKB), clkb=(5.5, 1.75))
    got = {tuple(sorted(c.owners)): c.cuts
           for c in _arrays(t, tmp_path, "via1")}
    assert got == {("mid",): 1, ("clkb",): 1}
    # counted without the drawn nets they are one array of two
    [both] = emirlib.cut_clusters(tmp_path / "top.gds", "top", LIM)[
        GDS["via1"]]
    assert both.cuts == 2 and both.owners is None
    assert {tuple(c.owners) for c in _arrays(t, tmp_path, "contact")} == {
        ("mid",)}


def test_a_cut_on_metal_nobody_names_has_no_owner(tmp_path):
    t = _drawn(tmp_path, *CLKB)
    assert {c.owners for c in _arrays(t, tmp_path, "via1")} == {
        None, frozenset({"mid"})}


def test_a_label_magic_does_not_list_leaves_the_owner_open(tmp_path):
    """magic joined that metal to another net (through a well, say) and calls
    it by the other name: its cuts may carry that net's current."""
    t = _drawn(tmp_path, *CLKB)
    t.labels["tap"] = [("metal1", t.kdb.Point(5500, 1750))]
    assert None in {c.owners for c in _arrays(t, tmp_path, "via1")}
    t = _named(t, clkb=(5.8, 1.75))
    assert None in {c.owners for c in _arrays(t, tmp_path, "via1")}


def _rate(t, c, i, node=1.0, pin=(10.5, 1)):
    """What the drawn net has on `c`, over its limit, where the nodes near it
    charge it with `node` A a cut; None where the node charge stands."""
    res = [("mid.t0", "mid.n99", 1.0), ("mid.t1", "mid.n99", 1.0)]
    volts = {"mid.t0": i, "mid.t1": -i, "mid.n99": 0.0}
    rnodes = {**PADS, "mid.n99": (.9, 1.0)}
    if pin:
        rnodes["mid"] = pin
    got = gate.cut_rater(lambda: t, rnodes, LIM)(
        c, "mid", (node,) * 3, res, volts)
    return got and got[0] / LIM["cuts"][c.gds]["limit"]


def test_a_via_beside_the_current_is_not_judged_by_its_nodes_charge(tmp_path):
    """The via to a metal2 that goes nowhere carries nothing, whatever the
    node under it does; one the whole current crosses keeps all of it."""
    t = _drawn(tmp_path, *CLKB[:3])
    [stub] = _arrays(t, tmp_path, "via1")
    assert _rate(t, stub, 0.3e-3) == pytest.approx(0.0, abs=1e-9)
    (tmp_path / "s").mkdir()
    t = _drawn(tmp_path / "s", ("metal1", (1, .5, 4, 1.5)),
               ("metal1", (7, .5, 10.5, 1.5)), ("metal2", (3, .5, 8, 1.5)),
               _via1(3.53, 1), _via1(7.43, .73), _via1(7.43, 1.25))
    one, two = sorted(_arrays(t, tmp_path / "s", "via1"),
                      key=lambda c: c.cuts)
    assert _rate(t, one, 0.3e-3) == pytest.approx(0.3 / 0.18)
    assert _rate(t, two, 0.3e-3) == pytest.approx(0.15 / 0.18)
    # and the same where the nodes near it carry next to nothing
    assert _rate(t, one, 0.3e-3, 1e-6) == pytest.approx(0.3 / 0.18)
    assert _rate(t, two, 0.3e-3, 1e-6) == pytest.approx(0.15 / 0.18)


@pytest.mark.parametrize("node", [.02, .16])
@pytest.mark.parametrize("amps", [.16, .2])
def test_a_contact_on_diffusion_is_held_to_its_own_limit(tmp_path, amps, node):
    """The layer's limit is a poly contact's 0.14 mA. A contact on diffusion
    takes 0.18 mA, whether the drawing raises its charge or lowers it."""
    t = _drawn(tmp_path, WIDE)
    c, *_ = _arrays(t, tmp_path, "contact")
    assert LIM["cuts"][c.gds]["limit"] == pytest.approx(.14e-3)
    assert _rate(t, c, amps * 1e-3 * c.cuts, node * 1e-3) == pytest.approx(
        amps / .18)


def test_a_via_the_pin_may_be_on_either_side_of_keeps_its_charge(tmp_path):
    t, _net = _hop(tmp_path)
    one = min(_arrays(t, tmp_path, "via1"), key=lambda c: c.box[0])
    assert _rate(t, one, 0.3e-3, 1e-6) == pytest.approx(0.3 / 0.18)
    assert _rate(t, one, 0.3e-3, 1e-6, pin=None) is None


def test_a_raised_via_keeps_the_peak_its_nodes_have(tmp_path):
    """The nodes near it carry a short 2 mA pulse, over the peak limit alone;
    a steady 0.3 mA must cross it, over the average one. It is held to the
    larger of each. (The finding is then the average: at that duty the peak
    rule is the average one again.)"""
    np = pytest.importorskip("numpy")
    t, _net = _hop(tmp_path)
    c = min(_arrays(t, tmp_path, "via1"), key=lambda c: c.box[0])
    time = np.linspace(0, 1e-6, 1001)
    w = emirlib.trapezoid_weights(time)
    i = .3e-3 * np.ones(1001)
    node = emwhole.three(np.where(np.arange(1001) < 8, 2e-3, 0), w)
    rate = gate.cut_rater(lambda: t, {
        **PADS, "mid.n99": (.9, 1.0), "mid": (10.5, 1)}, LIM)
    mean, _rms, peak = rate(
        c, "mid", node, [("mid.t0", "mid.n99", 1.0),
                         ("mid.t1", "mid.n99", 1.0)],
        {"mid.t0": i, "mid.t1": -i, "mid.n99": 0 * i, "mid": 0 * i}, w)
    assert (mean, peak) == (pytest.approx(.3e-3), pytest.approx(2e-3))


def test_a_ring_of_cuts_is_not_judged_by_the_array_inside_it(tmp_path):
    """mid's metal1 fills a square with a field of vias to a metal2 that goes
    nowhere, and a U of vias on metal nobody names runs round it."""
    legs = ((2, 2.3, 2.6, 6.4), (6.2, 2.3, 6.8, 6.4), (2, 5.8, 6.8, 6.4))
    ring = [(x, 2.6 + .7 * i) for x in (2.3, 6.5) for i in range(6)] + [
        (3.0 + .7 * i, 6.1) for i in range(5)]
    field = [(3.4 + .5 * i, 3 + .5 * j) for i in range(5) for j in range(5)]
    t = _drawn(tmp_path, WIDE, ("metal1", (3, 1, 5.8, 5.4)),
               ("metal2", (3, 2.6, 5.8, 5.4)),
               *[(m, b) for m in ("metal1", "metal2") for b in legs],
               *[_via1(x, y) for x, y in ring + field])
    u, inner = sorted(_arrays(t, tmp_path, "via1"), key=lambda c: c.cuts)
    assert (u.cuts, inner.cuts) == (17, 25) and u.owners is None
    assert _rate(t, inner, 0.3e-3) == pytest.approx(0.0, abs=1e-9)
    assert _rate(t, u, 0.3e-3) is None
    u.owners = inner.owners               # even were it known to be mid's
    assert _rate(t, u, 0.3e-3) is None


def test_a_tap_charged_through_the_substrate_is_not_let_off(tmp_path):
    t = _drawn(tmp_path, *CLKB[:3])
    [stub] = _arrays(t, tmp_path, "via1")
    stub.tap = True
    assert _rate(t, stub, 0.3e-3) is None


def test_the_drawing_settles_a_transient_too(tmp_path):
    """The node under the via to nowhere passes 1 mA in pulses: its charge
    is over, and the drawn net says the via has none of it."""
    np = pytest.importorskip("numpy")
    t = _drawn(tmp_path, *CLKB[:3])
    [stub] = _arrays(t, tmp_path, "via1")
    net = emirlib.FhNet("mid", "mid", nodes={
        "mid": (10.5, 1, 1.23), "k": (5, 1, 1.23), "a": (1, 1, 1.23)},
        segs=[("a", "k", 5.0, .55), ("k", "mid", 5.0, .55)])
    rnodes = {**PADS, "mid.n99": (.9, 1.0), "mid": (10.5, 1)}
    res = [("mid.t0", "mid.n99", 1.0), ("mid.t1", "mid.n99", 1.0)]
    time = np.linspace(0, 1e-6, 5)
    i = 1e-3 * np.array([0, 1, 1, 1, 0])
    volts = {"mid.t0": i, "mid.t1": -i, "mid.n99": 0 * i, "mid": 0 * i}

    def run(rate):
        return gate.analyse_tran(
            "tt", time, volts, {"mid": net}, rnodes, res,
            {GDS["via1"]: [stub]}, LIM, "l/x.gds", "top", rate=rate)
    v, _f = run(None)
    assert any(x["kind"].startswith("em_cut") for x in v)
    v, f = run(gate.cut_rater(lambda: t, rnodes, LIM))
    assert not any(x["kind"].startswith("em_cut") for x in v)
    [s] = f["cuts_settled_on_the_drawing"]
    assert s["node_ratio"] > 1 and s["ratio"] == pytest.approx(0, abs=1e-6)


def test_a_cut_the_drawing_cannot_judge_keeps_its_node_charge(tmp_path):
    t = _drawn(tmp_path, *CLKB[:3])
    [stub] = _arrays(t, tmp_path, "via1")
    def refuse():
        raise emirlib.EmirError("no drawing")
    rate = gate.cut_rater(refuse, PADS, LIM)
    assert rate(stub, "mid", (1.0,) * 3, [("mid.t0", "mid", 1.0)],
                {"mid.t0": 1e-3, "mid": 0.0}) is None


def _hop(tmp_path, near=1, far=1, *extra):
    """mid's metal1 stops at x = 4 and goes on at x = 7, with metal2 across
    the gap on `near` x 1 and `far` x 1 columns of via1. magic writes one
    wire at one height from pad to pad, with no node within 2 um of a via."""
    tmp_path.mkdir(exist_ok=True)
    t = _drawn(tmp_path, ("metal1", (1, 0, 4, 2)), ("metal1", (7, 0, 10.5, 2)),
               ("metal2", (3, 0, 8, 2)),
               *[_via1(x, .3 + .52 * k) for x, n in ((3.53, near), (7.43, far))
                 for k in range(n)], *extra)
    net = emirlib.FhNet("mid", "mid", nodes={
        "mid": (10.5, 1, 1.23), "a": (1, 1, 1.23)},
        segs=[("a", "mid", 2.0, .55)])
    return t, net


def _hop_over(t, net, arrays, tran=False, traced=True, tap=0.0):
    """Left edges of the via arrays the gate reports at 0.3 mA. `tap` A more
    comes in at (3.2, 1) and out at (3.9, 1), beside the vias at x = 3.53:
    all that the nodes near those carry."""
    rnodes = {**PADS, "mid.n99": (.9, 1.0), "mid": (10.5, 1)}
    res = [("mid.t0", "mid.n99", 1.0), ("mid.t1", "mid.n99", 1.0)]
    i = 0.3e-3 * (np.ones(5) if tran else 1.0)
    volts = {"mid.t0": i, "mid.t1": -i, "mid.n99": 0 * i, "mid": 0 * i}
    if tap:
        rnodes.update({"mid.n1": (3.2, 1.0), "mid.n2": (3.9, 1.0)})
        res += [("mid.n1", "mid.n99", 1.0), ("mid.n2", "mid.n99", 1.0)]
        volts.update({"mid.n1": 0 * i + tap, "mid.n2": 0 * i - tap})
        net = emirlib.FhNet("mid", "mid", nodes={
            **net.nodes, "k": (3.2, 1, 1.23), "m": (3.9, 1, 1.23)},
            segs=[*net.segs, ("k", "m", .7, .55)])
    kw = {"rate": gate.cut_rater(lambda: t, rnodes, LIM)} if traced else {}
    if tran:
        v, _f = gate.analyse_tran(
            "tt", np.linspace(0, 1e-6, 5), volts, {"mid": net}, rnodes, res,
            {GDS["via1"]: arrays}, LIM, "l/x.gds", "top", **kw)
    else:
        v, _f = gate.analyse("tt", volts, {"mid": net}, rnodes, res,
                             {GDS["via1"]: arrays}, LIM, [], 1.0, "l/x.gds",
                             "top", **kw)
    assert all(x["kind"].startswith("em_cut") for x in v)
    return {x["box_um"][0] for x in v}


@pytest.mark.parametrize("tran", [False, True])
@pytest.mark.parametrize("near, far, over", [
    (1, 1, {3.4, 7.3}), (1, 3, {3.4}), (3, 1, {7.3}), (3, 3, set())])
def test_a_hop_up_and_back_inside_one_wire_is_judged(tmp_path, tran, near,
                                                     far, over):
    """0.3 mA through one via is over (0.18 mA), however many cuts the other
    end of the hop has; three are enough."""
    t, net = _hop(tmp_path, near, far)
    assert _hop_over(t, net, _arrays(t, tmp_path, "via1"), tran) == over


def test_what_is_beside_a_hop_does_not_hide_it(tmp_path):
    """Nine cuts nobody names, and nine on mid's own stub, lie between."""
    grid = [(x + .52 * i, y + .52 * j) for x, y in ((4.9, 3.3), (1.3, 3.3))
            for i in range(3) for j in range(3)]
    t, net = _hop(tmp_path, 1, 3, ("metal1", (4.6, 3, 6.3, 4.7)),
                  ("metal2", (4.6, 3, 6.3, 4.7)), ("metal1", (1, 2, 2.7, 4.7)),
                  ("metal2", (1, 3, 2.7, 4.7)), *[_via1(x, y) for x, y in grid])
    arrays = _arrays(t, tmp_path, "via1")
    assert sorted(c.cuts for c in arrays) == [1, 3, 9, 9]
    assert _hop_over(t, net, arrays) == {3.4}


def test_an_array_the_drawing_cannot_settle_keeps_the_whole_current(tmp_path):
    t, net = _hop(tmp_path)
    arrays = _arrays(t, tmp_path, "via1")
    assert _hop_over(t, net, arrays, traced=False) == {3.4, 7.3}
    # two single vias 1.4 um apart are a loop: either may take all of it
    t, net = _hop(tmp_path / "loop", 0, 3, _via1(3.53, .3), _via1(3.53, 1.7))
    arrays = _arrays(t, tmp_path / "loop", "via1")
    assert sorted(c.cuts for c in arrays) == [1, 1, 3]
    assert _hop_over(t, net, arrays) == {3.4}


@pytest.mark.parametrize("tran", [False, True])
@pytest.mark.parametrize("near, over", [(1, {3.4}), (3, set())])
def test_a_via_is_held_to_what_crosses_it(tmp_path, tran, near, over):
    """The nodes near the first via carry 0.02 mA, so that is its charge;
    0.3 mA goes through it, in series with the rest of the wire. Three cuts
    share it and pass."""
    t, net = _hop(tmp_path, near, 3)
    arrays = _arrays(t, tmp_path, "via1")
    assert _hop_over(t, net, arrays, tran, tap=2e-5) == over
    # with nothing to say what crosses it, its nodes' charge is all there is
    assert 3.4 not in _hop_over(t, net, arrays, tran, traced=False, tap=2e-5)


@pytest.mark.parametrize("tran", [False, True])
def test_a_via_on_a_loop_keeps_its_nodes_charge(tmp_path, tran):
    """Two single vias 1.4 um apart share the 0.3 mA as their wires make
    them: neither must carry all of it."""
    t, net = _hop(tmp_path, 0, 3, _via1(3.53, .3), _via1(3.53, 1.7))
    arrays = _arrays(t, tmp_path, "via1")
    assert sorted(c.cuts for c in arrays) == [1, 1, 3]
    assert _hop_over(t, net, arrays, tran, tap=2e-5) == set()


# --- the gate on a real block ------------------------------------------------

LINK = ("LINK = 0.5\n", "LINK = 0.38\n")
STRIP = ("rect(top, sub3[0], vss_y0, sub3[2], sub3[3], M1)",
         "rect(top, sub3[0] + 0.07, vss_y0, sub3[2] - 0.07, sub3[3], M1)")
N0_ONE_CUT = (
    'rail_via(top, *centre(rows[k]["b"]), "via1", ("metal1", "metal2"),\n'
    '                 along="y")\n', 'via12(top, *centre(rows[k]["b"]))\n')
ONE_CUT = ("RAIL_CUTS = 3\n", "RAIL_CUTS = 1\n")


def _merge(monkeypatch, net):
    """Every extraction from here on has `net` back in one node: its wire
    resistors dropped, its pieces renamed to it."""
    real = layoutlib.run_magic_extract
    piece = re.compile(rf"(?<!\S){re.escape(net)}\.[tn]\d+(?!\S)")
    dropped = []

    def merged(*args, **kwargs):
        spice, log = real(*args, **kwargs)
        lines = []
        for line in Path(spice).read_text(encoding="utf-8").splitlines():
            line = piece.sub(net, line)
            tok = line.split()
            if tok and tok[0][0] in "Rr" and tok[1] == tok[2] == net:
                dropped.append(line)
            else:
                lines.append(line)
        Path(spice).write_text("\n".join(lines) + "\n", encoding="utf-8")
        return spice, log

    monkeypatch.setattr(layoutlib, "run_magic_extract", merged)
    return dropped


def _dac_tile(tmp_path, *edits):
    """(findings, {net: its worst unsplit_nets row}) of the em_ir gate on the
    DAC tile's analog block, its generator edited."""
    ws = faults.make_scratch_workspace(
        tmp_path, REPO / "corpus" / "msde" / "dac_tile", "msde", "dac_tile")
    gen = ws / "analog" / "layout" / "gen_dac_tile_analog.py"
    text = gen.read_text(encoding="utf-8")
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    gen.write_text(text, encoding="utf-8")
    payload, _code = gate.run(["--workspace", str(ws / "analog"),
                               "--block", "dac_tile_analog"])
    nets: dict = {}
    for corner in payload["by_corner"].values():
        for row in corner["unsplit_nets"]:
            if row["ratio"] >= nets.get(row["net"], row)["ratio"]:
                nets[row["net"]] = row
    return payload["violations"], nets


@pytest.mark.slow
def test_the_dac_tile_passes_and_names_the_nets_magic_left_whole(tmp_path):
    found, nets = _dac_tile(tmp_path)
    assert found == []
    assert nets["a_5218_2838"]["traced"] and nets["a_1674_3230"]["traced"]


@pytest.mark.slow
def test_a_thin_link_and_a_single_via_on_whole_nets_fail_by_name(tmp_path):
    """The tile as first drawn. Every other rule passed it: magic gives
    neither net a wire resistor."""
    found, _nets = _dac_tile(tmp_path, LINK, N0_ONE_CUT)
    assert {v["kind"] for v in found} == {"em_net_unsplit"}
    assert {v["net"]: v["layer"] for v in found} == {
        "a_5218_2838": "via1", "a_1674_3230": "metal1"}


@pytest.mark.slow
def test_a_split_nets_thin_strip_fails_though_magic_writes_it_wide(tmp_path):
    """The ladder's foot down a 0.24 um strip to the vss rail, which the DRC
    allows. magic writes no segment of vss under 1 um wide, so the density
    read from its widths passes the strip (issue #780)."""
    found, _nets = _dac_tile(tmp_path, STRIP)
    assert {(v["kind"], v["net"], v["layer"], v["width_um"])
            for v in found} == {("em_wire_over", "vss", "metal1", 0.24)}
    fh, = tmp_path.rglob("log/em_ir/*.fh")
    vss = emirlib.parse_fh(fh.read_text(encoding="utf-8"))["vss"]
    assert min(w for _a, _b, w, _h in vss.segs) == 1.0


@pytest.mark.slow
@pytest.mark.parametrize("edits, over", [((), False), ((ONE_CUT,), True)])
def test_a_supply_net_merged_back_is_judged_on_its_drawing(
        tmp_path, monkeypatch, edits, over):
    """vss carries more than one cut takes. As one node it is named either
    way, and fails only where the drawing has the one cut."""
    dropped = _merge(monkeypatch, "vss")
    found, nets = _dac_tile(tmp_path, *edits)
    assert dropped and nets["vss"]["traced"]
    assert ("vss" in {v.get("net") for v in found
                      if v["kind"] == "em_net_unsplit"}) is over
    if not over:
        assert found == []


@pytest.mark.slow
def test_findings_of_both_benches_reach_the_gates_result(
        tmp_path, monkeypatch):
    """The ota has an operating-point and a transient bench: a finding of
    either one fails the gate."""
    ws = faults.make_scratch_workspace(
        tmp_path, REPO / "corpus" / "ade" / "ota", "ade", "ota")

    def plant(name, kind):
        real = getattr(gate, name)

        def planted(*args):
            _v, facts = real(*args)
            given = inspect.signature(real).bind(*args).arguments
            bench = "tran" if "weights" in given else "op"
            return [checklib.violation(
                "em_ir", "error", str(given["rel_gds"]), given["topcell"],
                kind, ["n", given["corner_name"]], "planted", "emirlib",
                bench=bench)], facts

        monkeypatch.setattr(gate, name, planted)

    plant("check_unsplit", "em_net_unsplit")
    plant("check_drawn_wires", "em_wire_over")
    payload, out = gate.run(["--workspace", str(ws), "--block", "ota"])
    assert {(v["kind"], v.get("bench")) for v in payload["violations"]} == {
        (kind, bench) for kind in ("em_net_unsplit", "em_wire_over")
        for bench in ("op", "tran")}
    assert checklib.emit(payload, out) == 1
