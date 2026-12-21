"""The tile's power feed to a hard macro (#700): feedlib's solve and judge
on a hand-built PSM netlist, check_top_harden's macro_feed_over on it, and
check_analog_em_ir's supply currents. No OpenROAD: the netlist is written
the way write_pg_spice writes one."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[1] / "engine"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "lib"))

import emirlib  # noqa: E402
import feedlib  # noqa: E402

pytest.importorskip("scipy")

DBU = 2000
DIE_UM = (0.0, 0.0, 160.0, 220.0)
SHEET = {"Metal3": 0.09, "Metal4": 0.09, "Metal5": 0.06}
STRIPE_UM = 1.6        # a PDN Metal4 stripe
STEP_UM = 20.0         # PSM's node pitch along a stripe


def _name(layer: str, x_um: float, y_um: float, kind: str = "Node") -> str:
    return f"{kind}_{layer}_{round(x_um * DBU)}_{round(y_um * DBU)}"


def _facts(stripes_x: list[float], net: str = "VGND") -> dict:
    """One full-height Metal4 stripe at each x, a 10 um Metal5 strap across
    the die at the macro's height joined to each stripe by an array of 8
    via4 cuts, and the macro's pin tied to the strap at the die's middle
    (PSM's 1 mOhm tie to its ITermNode, which the current source draws
    from)."""
    lines, k = [], 0

    def r(a, b, ohm):
        nonlocal k
        lines.append(f"R{k} {a} {b} R={ohm:.6e}")
        k += 1

    y_mac = 110.0
    ys = [i * STEP_UM for i in range(int(DIE_UM[3] / STEP_UM) + 1)]
    if y_mac not in ys:
        ys = sorted(ys + [y_mac])
    for x in stripes_x:
        for y0, y1 in zip(ys, ys[1:]):
            r(_name("Metal4", x, y0), _name("Metal4", x, y1),
              SHEET["Metal4"] * (y1 - y0) / STRIPE_UM)
        r(_name("Metal4", x, y_mac), _name("Metal5", x, y_mac), 4.5 / 8)
    xs = sorted(set(stripes_x) | {80.0})
    for x0, x1 in zip(xs, xs[1:]):
        r(_name("Metal5", x0, y_mac), _name("Metal5", x1, y_mac),
          SHEET["Metal5"] * (x1 - x0) / 10.0)
    tie = _name("Metal5", 80.0, y_mac, "ITermNode")
    r(_name("Metal5", 80.0, y_mac), tie, 1e-3)
    lines.append(f"I0 {tie} 0 DC 1.000e+00")
    lines.append(f"V0 {_name('Metal4', stripes_x[0], 0.0)} 0 DC 0.000000")
    ports = [("Metal4", round((x - STRIPE_UM / 2) * DBU), 0,
              round((x + STRIPE_UM / 2) * DBU), round(DIE_UM[3] * DBU))
             for x in stripes_x]
    return {"dbu": DBU, "die": tuple(round(v * DBU) for v in DIE_UM),
            "sheet": dict(SHEET), "ports": {net: ports},
            "netlists": {net: "\n".join(lines) + "\n"}}


def _judge(facts, ma, net="VGND"):
    return feedlib.judge(net, facts, ma * 1e-3, 10.0, emirlib.load_limits(),
                         feedlib.cut_table())


def test_one_stripe_carrying_the_macro_is_over_its_em_limit():
    # 3 mA down one 1.6 um Metal4 stripe: 1.5 mA each way against
    # 0.67 mA/um * 1.6 um = 1.07 mA
    row = _judge(_facts([80.0]), 3.0)
    w = row["worst_wire"]
    assert w["layer"] == "Metal4"
    assert w["width_um"] == pytest.approx(STRIPE_UM)
    assert w["limit_ma"] == pytest.approx(0.67 * STRIPE_UM)
    assert w["ma"] == pytest.approx(1.5)
    assert row["wires_over"] > 0
    # 3 mA through one array of 8 via4 cuts (0.18 mA each) is over too
    assert row["worst_cut"]["cuts"] == 8
    assert row["cuts_over"] > 0


def test_more_stripes_share_the_same_current_under_its_limits():
    row = _judge(_facts([10.0, 40.0, 80.0, 120.0, 150.0]), 3.0)
    assert row["wires_over"] == 0 and row["cuts_over"] == 0
    assert row["worst_wire"]["ratio"] < 1 and row["worst_cut"]["ratio"] < 1
    assert 0 < row["drop_mv"] < _judge(_facts([80.0]), 3.0)["drop_mv"]


def test_the_drop_is_the_current_through_the_stripes_resistance():
    # one stripe, macro at 110 um: 110 um and 110 um of Metal4 in
    # parallel to the two ends, plus the via array (the drop is at the
    # grid node the pin ties to: PSM's 1 mOhm tie is not the grid's)
    row = _judge(_facts([80.0]), 1.0)
    half = SHEET["Metal4"] * 110.0 / STRIPE_UM
    assert row["drop_mv"] == pytest.approx(
        1.0 * (half / 2 + 4.5 / 8), rel=1e-6)


def test_a_macro_no_full_height_port_reaches_is_refused():
    facts = _facts([80.0])
    layer, x0, _y0, x1, _y1 = facts["ports"]["VGND"][0]
    facts["ports"]["VGND"] = [(layer, x0, 0, x1, 50 * DBU)]
    with pytest.raises(feedlib.FeedError, match="height"):
        _judge(facts, 1.0)


def test_a_netlist_with_no_macro_current_is_refused():
    facts = _facts([80.0])
    facts["netlists"]["VGND"] = "\n".join(
        ln for ln in facts["netlists"]["VGND"].splitlines()
        if not ln.startswith("I"))
    with pytest.raises(feedlib.FeedError, match="current source"):
        _judge(facts, 1.0)


def test_a_pin_shape_the_grid_does_not_reach_carries_nothing():
    facts = _facts([10.0, 40.0, 80.0, 120.0, 150.0])
    tie = _name("Metal5", 80.0, 110.0, "ITermNode")
    facts["netlists"]["VGND"] += (
        f"R900 {_name('Metal2', 7.0, 7.0)} {tie} R=1.000000e-03\n")
    assert _judge(facts, 3.0)["taps"] == 1


def test_a_layer_em_limits_does_not_rate_is_refused():
    facts = _facts([80.0])
    facts["netlists"]["VGND"] = facts["netlists"]["VGND"].replace(
        "Metal5", "Metal9")
    with pytest.raises(feedlib.FeedError):
        _judge(facts, 1.0)


# -- check_top_harden.feed_check: the gate the issue asks for --

SPEC = {"macros": [{"cell": "tile_analog", "instance": "u_analog",
                    "power": {"vdd": "vdd", "vss": "vss"}}]}


def _gate(monkeypatch, tmp_path, stripes, loads, metrics=None, spec=SPEC):
    import check_top_harden

    def probe(odb, instance, nets, out_dir):
        assert instance == "u_analog" and nets == ["VPWR", "VGND"]
        facts = _facts(stripes, "VPWR")
        facts["ports"]["VGND"] = facts["ports"]["VPWR"]
        facts["netlists"]["VGND"] = facts["netlists"]["VPWR"]
        return facts

    monkeypatch.setattr(check_top_harden.feedlib, "probe", probe)
    return check_top_harden.feed_check(
        tmp_path / "tile.odb", tmp_path / "feed", spec,
        {"u_analog": {"corner": "ff", **loads}}, metrics or {})


def test_a_thin_feed_to_the_macro_is_macro_feed_over_on_vgnd(
        monkeypatch, tmp_path):
    # the bench draws 0.6 mA from vdd and its inputs put 2.4 mA more into
    # the block, all of it out through vss: one stripe per supply carries
    # VPWR's and fails VGND's
    facts, violations = _gate(monkeypatch, tmp_path, [80.0],
                              {"VPWR": 0.6, "VGND": 3.0})
    assert violations
    assert {v["kind"] for v in violations} == {"macro_feed_over"}
    assert {v["net"] for v in violations} == {"VGND"}
    assert all(v["severity"] == "error" for v in violations)
    wire = next(v for v in violations if "wire" in v["msg"])
    assert "Metal4" in wire["msg"] and "u_analog.vss" in wire["msg"]
    assert "1.07 mA" in wire["msg"]
    assert facts["u_analog"]["VGND"]["wires_over"] > 0
    assert facts["u_analog"]["VPWR"]["wires_over"] == 0


def test_the_same_macro_fed_from_more_stripes_passes(monkeypatch, tmp_path):
    facts, violations = _gate(monkeypatch, tmp_path,
                              [10.0, 40.0, 80.0, 120.0, 150.0],
                              {"VPWR": 0.6, "VGND": 3.0})
    assert violations == []
    assert facts["u_analog"]["corner"] == "ff"


def test_the_drop_at_the_macro_counts_against_the_ir_budget(
        monkeypatch, tmp_path):
    # 0.3 mA: no segment is over, but 1.5 V rail, 5 % = 75 mV, and the
    # flow already spent 74 mV of it on the cells
    metrics = {"ir__drop__worst": 0.074, "ir__voltage__worst": 1.5 - 0.074}
    _facts_, violations = _gate(monkeypatch, tmp_path, [80.0],
                                {"VPWR": 0.3, "VGND": 0.3}, metrics)
    assert {v["kind"] for v in violations} == {"macro_feed_over"}
    assert all("drop" in v["msg"] for v in violations)
    assert {v["net"] for v in violations} == {"VPWR", "VGND"}
    _facts_, violations = _gate(monkeypatch, tmp_path, [80.0],
                                {"VPWR": 0.3, "VGND": 0.3},
                                {**metrics, "ir__drop__worst": 0.01})
    assert violations == []


def test_the_spec_ir_budget_replaces_the_default(monkeypatch, tmp_path):
    spec = {**SPEC, "harden_signoff": {"ir_budget_pct": 10}}
    metrics = {"ir__drop__worst": 0.074, "ir__voltage__worst": 1.5 - 0.074}
    _facts_, violations = _gate(monkeypatch, tmp_path, [80.0],
                                {"VPWR": 0.3, "VGND": 0.3}, metrics, spec)
    assert violations == []


def test_a_feed_the_solver_cannot_solve_is_a_refusal(monkeypatch, tmp_path):
    import check_top_harden
    from checklib import CheckError

    def probe(odb, instance, nets, out_dir):
        raise feedlib.FeedError("PSM did not write the power grid")

    monkeypatch.setattr(check_top_harden.feedlib, "probe", probe)
    with pytest.raises(CheckError, match="power feed to u_analog"):
        check_top_harden.feed_check(tmp_path / "t.odb", tmp_path, SPEC,
                                    {"u_analog": {"corner": "tt",
                                                  "VPWR": 1, "VGND": 1}},
                                    {})


def test_the_macro_load_is_its_benchs_worst_supply_current(monkeypatch,
                                                           tmp_path):
    import check_analog_em_ir
    import check_top_harden
    from checklib import CheckError

    worst = {"vdd": {"ma": 0.6, "corner": "ff"},
             "bmsb": {"ma": 2.4, "corner": "ss"},
             "blsb": {"ma": -0.1, "corner": "tt"}}
    monkeypatch.setattr(check_analog_em_ir, "run", lambda argv: (
        {"status": "pass", "supply_ma_worst": worst}, None))
    loads = check_top_harden.macro_supply_ma(tmp_path, SPEC)
    assert loads == {"u_analog": {"VPWR": 0.6, "VGND": pytest.approx(3.0),
                                  "corner": "ff"}}
    del worst["vdd"]
    with pytest.raises(CheckError, match="supply pin vdd"):
        check_top_harden.macro_supply_ma(tmp_path, SPEC)


# -- check_analog_em_ir.supply_currents --

def test_supply_currents_follow_each_sources_branch():
    import check_analog_em_ir
    bench = ("* tb\nvdd vdd 0 dc 1.8\nvb bmsb 0 dc 1.8\nvl blsb 0 dc 0\n"
             "xdut bmsb blsb vout vdd 0 tile\n")
    out = ("vdd#branch = -3.0e-04\nvb#branch = -2.0e-05\n"
           "vl#branch = 1.0e-06\n")
    got = check_analog_em_ir.supply_currents(
        bench, ["bmsb", "blsb", "vout", "vdd", "0"],
        ["bmsb", "blsb", "vout", "vdd", "vss"], out)
    assert got == {"bmsb": pytest.approx(0.02), "blsb": pytest.approx(-0.001),
                   "vdd": pytest.approx(0.3)}
