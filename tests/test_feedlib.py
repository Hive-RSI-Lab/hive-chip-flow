"""The tile's power feed to a hard macro (#700): feedlib's solve and judge
on a hand-built PSM netlist, check_top_harden's macro_feed_over on it, and
check_analog_em_ir's supply currents. No OpenROAD: the netlist is written
the way write_pg_spice writes one."""
from __future__ import annotations

import json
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
CUT_OHM = {f"Via{k}": 4.5 for k in range(1, 5)}   # the tech LEF's per cut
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
            "sheet": dict(SHEET), "cut_ohm": dict(CUT_OHM),
            "ports": {net: ports},
            "netlists": {net: "\n".join(lines) + "\n"}}


def _judge(facts, ma, net="VGND", ir_ma=None):
    return feedlib.judge(net, facts, ma * 1e-3, 10.0, emirlib.load_limits(),
                         feedlib.cut_table(),
                         None if ir_ma is None else ir_ma * 1e-3)


def _two_stripes(wide_um: float, narrow_um: float) -> dict:
    """Two full-height Metal4 stripes, at x = 40 and 120 um, of the widths
    given, and the macro's pin tied (PSM's 1 mOhm ties) straight to both at
    y = 110 um: no strap between them, so only the pin joins them."""
    lines, k = [], 0
    ys = [0.0, 110.0, 220.0]
    tie = _name("Metal4", 80.0, 110.0, "ITermNode")
    for x, w in ((40.0, wide_um), (120.0, narrow_um)):
        for y0, y1 in zip(ys, ys[1:]):
            lines.append(f"R{k} {_name('Metal4', x, y0)} "
                         f"{_name('Metal4', x, y1)} "
                         f"R={SHEET['Metal4'] * (y1 - y0) / w:.6e}")
            k += 1
        lines.append(f"R{k} {_name('Metal4', x, 110.0)} {tie} R=1.000000e-03")
        k += 1
    lines.append(f"I0 {tie} 0 DC 1.000e+00")
    ports = [("Metal4", round((x - w / 2) * DBU), 0, round((x + w / 2) * DBU),
              round(DIE_UM[3] * DBU))
             for x, w in ((40.0, wide_um), (120.0, narrow_um))]
    return {"dbu": DBU, "die": tuple(round(v * DBU) for v in DIE_UM),
            "sheet": dict(SHEET), "cut_ohm": dict(CUT_OHM),
            "ports": {"VGND": ports},
            "netlists": {"VGND": "\n".join(lines) + "\n"}}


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


def test_the_pins_shapes_are_one_node_so_the_stiffer_stripe_carries_more():
    # PSM joins every shape of the pin to its one pin node with no
    # resistance: a stripe of twice the width takes twice the current (2/3
    # of 3 mA, 1 mA each way, over 0.67 * 3.2 = 2.14 mA), not half of it,
    # and the drop is the two in parallel
    row = _judge(_two_stripes(3.2, 1.6), 3.0)
    assert row["taps"] == 2
    wide = SHEET["Metal4"] * 110.0 / 3.2 / 2      # each stripe, both ways
    narrow = SHEET["Metal4"] * 110.0 / 1.6 / 2
    assert row["drop_mv"] == pytest.approx(
        3.0 * wide * narrow / (wide + narrow), rel=1e-6)
    assert row["worst_wire"]["ratio"] == pytest.approx(
        1.0 / (0.67 * 3.2), rel=1e-6)


def test_the_drop_is_taken_at_the_ir_current_and_em_at_its_own():
    em = _judge(_facts([80.0]), 1.0)
    both = _judge(_facts([80.0]), 1.0, ir_ma=4.0)
    assert both["worst_wire"] == em["worst_wire"]
    assert both["drop_mv"] == pytest.approx(4.0 * em["drop_mv"])
    assert both["ir_ma"] == pytest.approx(4.0)


def test_a_segment_carrying_current_under_a_name_it_cant_read_is_refused():
    facts = _facts([80.0])
    a, b = _name("Metal4", 80.0, 100.0), _name("Metal4", 80.0, 110.0)
    old = next(ln for ln in facts["netlists"]["VGND"].splitlines()
               if f" {a} {b} " in ln)
    ohm = float(old.split("R=")[1])
    facts["netlists"]["VGND"] = facts["netlists"]["VGND"].replace(
        old, f"R800 {a} mid_7 R={ohm / 2:.6e}\nR801 mid_7 {b} "
        f"R={ohm / 2:.6e}")
    with pytest.raises(feedlib.FeedError, match="can't be judged"):
        _judge(facts, 3.0)


def test_a_via_counts_its_cuts_from_the_odbs_cut_resistance():
    facts = _facts([80.0])
    # the same via resistance over a cut of twice the resistance: twice
    # the cuts
    facts["cut_ohm"]["Via4"] = 9.0
    assert _judge(facts, 3.0)["worst_cut"]["cuts"] == 16
    del facts["cut_ohm"]["Via4"]
    with pytest.raises(feedlib.FeedError, match="Via4|via4"):
        _judge(facts, 3.0)


def test_a_slanted_link_is_judged_at_the_layers_narrowest_drawn_wire():
    # PSM meshes a wide shape (a cell's pin) with links that run on a
    # slant; length over resistance reads no width from those. The stripe's
    # segment at x=80 (the worst wire, over its limit) split at a node off
    # its axis into a short link with most of its resistance (0.09 um by
    # length over R) and a long one with the rest (15 um): the same total
    # resistance, so the same current through both, and each is judged at
    # the narrowest straight Metal4 wire, the 1.6 um stripe
    facts = _facts([80.0])
    base = _judge(_facts([80.0]), 3.0)
    a, b = _name("Metal4", 80.0, 100.0), _name("Metal4", 80.0, 110.0)
    mid = _name("Metal4", 80.3, 100.4)
    old = next(ln for ln in facts["netlists"]["VGND"].splitlines()
               if f" {a} {b} " in ln)
    ohm = float(old.split("R=")[1])
    facts["netlists"]["VGND"] = facts["netlists"]["VGND"].replace(
        old, f"R800 {a} {mid} R={0.9 * ohm:.6e}\nR801 {mid} {b} "
        f"R={0.1 * ohm:.6e}")
    row = _judge(facts, 3.0)
    assert row["drop_mv"] == pytest.approx(base["drop_mv"])
    assert row["worst_wire"]["width_um"] == pytest.approx(STRIPE_UM)
    assert row["worst_wire"]["ratio"] == pytest.approx(
        base["worst_wire"]["ratio"])
    # the one over segment is now two links over, at its ratio, not ten
    # times it
    assert row["wires_over"] == base["wires_over"] + 1


def _slant(facts, at_um: float = 80.0):
    """The stripe at x=at_um's segment from y=100 to 110 split at a node
    off its axis: one straight link (90 % of the resistance) and one
    slanted (10 %)."""
    a, b = _name("Metal4", at_um, 100.0), _name("Metal4", at_um, 110.0)
    mid = _name("Metal4", at_um + 0.3, 100.4)
    old = next(ln for ln in facts["netlists"]["VGND"].splitlines()
               if f" {a} {b} " in ln)
    ohm = float(old.split("R=")[1])
    facts["netlists"]["VGND"] = facts["netlists"]["VGND"].replace(
        old, f"R800 {a} {mid} R={0.9 * ohm:.6e}\nR801 {mid} {b} "
        f"R={0.1 * ohm:.6e}")
    return facts


def test_a_slanted_link_takes_the_narrowest_straight_wire_not_the_widest():
    # a second stripe, at x=40, drawn half as wide (twice the resistance per
    # length) sets the width the slanted Metal4 link on the x=80 stripe is
    # judged at, though that stripe is drawn at the full width
    narrow = STRIPE_UM / 2
    facts = _slant(_facts([40.0, 80.0]))
    at40 = f"Node_Metal4_{round(40.0 * DBU)}_"
    lines = []
    for ln in facts["netlists"]["VGND"].splitlines():
        parts = ln.split()
        if len(parts) == 4 and parts[1].startswith(at40) \
                and parts[2].startswith(at40):
            ln = f"{parts[0]} {parts[1]} {parts[2]} " \
                 f"R={2 * float(parts[3][2:]):.6e}"
        lines.append(ln)
    facts["netlists"]["VGND"] = "\n".join(lines) + "\n"
    edges = feedlib.parse_netlist(facts["netlists"]["VGND"])[0]
    widths = feedlib.drawn_widths([(e, 0.0) for e in edges], facts["sheet"],
                                  DBU)
    assert widths["Metal4"] == pytest.approx(narrow)
    worst = _judge(facts, 3.0)["worst_wire"]
    (x0, y0), (x1, y1) = worst["from_um"], worst["to_um"]
    assert x0 != x1 and y0 != y1          # the slanted link is the worst
    assert worst["width_um"] == pytest.approx(narrow)


def test_a_slanted_link_with_no_straight_wire_on_its_layer_is_refused():
    # every segment of the stripe slanted: no drawn Metal4 width to judge
    # them at, and they carry the macro's current
    facts = _facts([80.0])
    lines = []
    for ln in facts["netlists"]["VGND"].splitlines():
        parts = ln.split()
        if len(parts) == 4 and parts[1].startswith("Node_Metal4_") \
                and parts[2].startswith("Node_Metal4_"):
            a, b = parts[1], parts[2]
            x, y = (int(v) for v in b.split("_")[2:])
            mid = f"Node_Metal4_{x + 600}_{y - 800}"
            ohm = float(parts[3][2:])
            ln = (f"{parts[0]} {a} {mid} R={ohm / 2:.6e}\n"
                  f"{parts[0]}s {mid} {b} R={ohm / 2:.6e}")
        lines.append(ln)
    facts["netlists"]["VGND"] = "\n".join(lines) + "\n"
    with pytest.raises(feedlib.FeedError,
                       match="no straight Metal4 wire to read a width from"):
        _judge(facts, 3.0)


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
    (tmp_path / "tile.odb").write_bytes(b"")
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
    (tmp_path / "t.odb").write_bytes(b"")
    with pytest.raises(CheckError, match="power feed to u_analog"):
        check_top_harden.feed_check(tmp_path / "t.odb", tmp_path, SPEC,
                                    {"u_analog": {"corner": "tt",
                                                  "VPWR": 1, "VGND": 1}},
                                    {})


def test_a_finished_harden_with_no_odb_is_a_refusal(tmp_path):
    import check_top_harden
    from checklib import CheckError

    with pytest.raises(CheckError, match="wrote no t.odb"):
        check_top_harden.feed_check(tmp_path / "t.odb", tmp_path, SPEC,
                                    {"u_analog": {"corner": "tt",
                                                  "VPWR": 1, "VGND": 1}},
                                    {})


def test_the_macro_load_is_its_benchs_worst_supply_current(monkeypatch,
                                                           tmp_path):
    import check_top_harden
    from checklib import CheckError

    worst = {"vdd": {"ma": 0.6, "corner": "ff"},
             "bmsb": {"ma": 2.4, "corner": "ss"},
             "blsb": {"ma": -0.1, "corner": "tt"}}
    monkeypatch.setattr(check_top_harden, "em_ir_record", lambda a: (
        {"status": "pass", "supply_ma_worst": worst,
         "recorded_ts": "2026-01-02T03:04:05"}))
    loads = check_top_harden.macro_supply_ma(tmp_path, SPEC)
    assert loads == {"u_analog": {
        "VPWR": 0.6, "VGND": pytest.approx(3.0), "corner": "ff",
        "ir": {"VPWR": 0.6, "VGND": pytest.approx(3.0)}, "tran": False,
        "from": "2026-01-02T03:04:05"}}
    del worst["vdd"]
    with pytest.raises(CheckError, match="supply pin vdd"):
        check_top_harden.macro_supply_ma(tmp_path, SPEC)


def _recorded(facts: dict, failing: bool = False) -> dict:
    """An em_ir record as gate.py writes it: the check's report through
    gate.evaluate, which keeps what a check reports beyond the standard
    envelope under "facts", stamped with state.json's ts."""
    import gate
    report = {"script": "check_analog_em_ir", "status": "ok", "counts": {},
              "violations": [{"severity": "error", "kind": "em_over"}]
              if failing else [], **facts}
    return {**gate.evaluate("em_ir", {"fail_severities": ["error"]}, report),
            "recorded_ts": "2026-01-02T03:04:05"}


def test_a_record_counts_only_when_fresh_finished_and_current(monkeypatch,
                                                               tmp_path):
    import check_top_harden
    import statelib
    from checklib import CheckError

    analog = tmp_path / "analog"
    analog.mkdir()
    with pytest.raises(CheckError, match="no recorded em_ir"):
        check_top_harden.em_ir_record(analog)

    def state(status):
        (analog / "state.json").write_text(json.dumps({
            "skill": "ade", "gates": {"em_ir": {
                "status": status, "last": {"ts": "2026-01-02T03:04:05"}}}}))

    verdict = {"fresh": False, "changed_inputs": ["analog_tb"]}
    monkeypatch.setattr(statelib, "freshness_report",
                        lambda data, ws: {"gates": {"em_ir": verdict}})
    for status in ("error", None):
        state(status)
        with pytest.raises(CheckError, match="not a finished run"):
            check_top_harden.em_ir_record(analog)
    state("pass")
    with pytest.raises(CheckError, match=r"stale \(analog_tb\)"):
        check_top_harden.em_ir_record(analog)
    verdict.update(fresh=True, changed_inputs=[])
    with pytest.raises(CheckError, match="not the em_ir result"):
        check_top_harden.em_ir_record(analog)
    rec = analog / "reports" / "recorded" / "gate-em_ir.json"
    rec.parent.mkdir(parents=True)
    rec.write_text(json.dumps(_recorded({})))
    with pytest.raises(CheckError, match="predates the supply currents"):
        check_top_harden.em_ir_record(analog)
    # the currents only count where gate.py records them, under "facts"
    rec.write_text(json.dumps({**_recorded({}), "supply_ma_worst": {}}))
    with pytest.raises(CheckError, match="predates the supply currents"):
        check_top_harden.em_ir_record(analog)
    rec.write_text(json.dumps(_recorded({"supply_ma_worst": {}})))
    got = check_top_harden.em_ir_record(analog)
    assert got["supply_ma_worst"] == {}
    assert got["recorded_ts"] == "2026-01-02T03:04:05"
    # a fail on the block's own em limits still ran its bench and drew its
    # current, so its supply currents load the feed without a re-run
    state("fail")
    worst = {"vdd": {"ma": 0.6, "corner": "ss"}}
    rec.write_text(json.dumps(_recorded({"supply_ma_worst": worst},
                                        failing=True)))
    got = check_top_harden.em_ir_record(analog)
    assert got["supply_ma_worst"] == worst and got["status"] == "fail"


def test_a_bench_that_draws_no_supply_current_is_a_refusal(monkeypatch,
                                                            tmp_path):
    """A block biased off in its em_ir bench draws nothing: its feed would
    be judged at no load and pass with nothing judged."""
    import check_top_harden
    from checklib import CheckError

    monkeypatch.setattr(check_top_harden, "em_ir_supply", lambda a: (
        {"status": "pass", "recorded_ts": "2026-01-02T03:04:05",
         "supply_ma_worst": {"vdd": {"ma": 0.0, "corner": "tt"},
                             "bmsb": {"ma": 1.0, "corner": "ss"}}}))
    with pytest.raises(CheckError, match="draws no current through "
                                         "tile_analog's supply pin vdd"):
        check_top_harden.macro_supply_ma(tmp_path, SPEC)


def test_with_no_fresh_record_the_bench_runs_on_the_block_as_it_is(
        monkeypatch, tmp_path):
    """No fresh em_ir record (a scratch copy, a bench edited since):
    the load is what the bench draws now, never a stale record's, and a
    bench that cannot run either is a refusal naming both."""
    import check_analog_em_ir
    import check_top_harden
    from checklib import CheckError

    def no_record(analog):
        raise CheckError("the analog side's em_ir record is stale "
                         "(analog_tb), so ...; run the analog side's em_ir "
                         "gate (...) and harden again")

    ran = []

    def bench(argv):
        ran.append(argv)
        return {"status": "pass",
                "supply_ma_worst": {"vdd": {"ma": 0.6, "corner": "ss"}}}, None

    monkeypatch.setattr(check_top_harden, "em_ir_record", no_record)
    monkeypatch.setattr(check_analog_em_ir, "run", bench)
    load = check_top_harden.macro_supply_ma(tmp_path, SPEC)["u_analog"]
    assert ran == [["--workspace", str(tmp_path / "analog")]]
    assert (load["VPWR"], load["corner"], load["from"]) == (0.6, "ss", "bench")

    def broken(argv):
        raise CheckError("no layout_ref/<cell>_emir_tb.cir")

    monkeypatch.setattr(check_analog_em_ir, "run", broken)
    with pytest.raises(CheckError, match=r"stale \(analog_tb\).*did not run "
                                         r"here either: no layout_ref"):
        check_top_harden.macro_supply_ma(tmp_path, SPEC)


def test_a_transient_bench_loads_em_at_the_pulsed_current_and_ir_at_peak(
        monkeypatch, tmp_path):
    import check_top_harden

    worst = {"vdd": {"ma": 0.6, "corner": "ff"}}
    tran = {"pins": {"vdd": {"mean": 0.5, "rms": 0.9, "peak": 8.0}},
            "return": {"mean": 0.7, "rms": 1.1, "peak": 9.0}}
    monkeypatch.setattr(check_top_harden, "em_ir_record", lambda a: (
        {"status": "pass", "supply_ma_worst": worst,
         "supply_tran_worst": tran}))
    load = check_top_harden.macro_supply_ma(tmp_path, SPEC)["u_analog"]
    # em_limits.yaml: rms_factor 1.0, duty_floor 0.1
    assert load["VPWR"] == pytest.approx(0.9)       # its rms
    assert load["VGND"] == pytest.approx(1.1)
    assert load["ir"] == {"VPWR": 8.0, "VGND": 9.0}
    assert load["tran"] is True
    del tran["pins"]["vdd"]
    from checklib import CheckError
    with pytest.raises(CheckError, match="transient"):
        check_top_harden.macro_supply_ma(tmp_path, SPEC)


def test_the_feed_drop_counts_the_transients_peak(monkeypatch, tmp_path):
    # 0.3 mA on average passes the budget (see above); the same block
    # peaking at 30 mA puts a hundred times the drop at the macro
    metrics = {"ir__drop__worst": 0.01, "ir__voltage__worst": 1.5 - 0.01}
    loads = {"VPWR": 0.3, "VGND": 0.3, "tran": True,
             "ir": {"VPWR": 30.0, "VGND": 30.0}}
    facts, violations = _gate(monkeypatch, tmp_path, [80.0], loads, metrics)
    assert violations and all("peak" in v["msg"] for v in violations)
    assert facts["u_analog"]["VGND"]["wires_over"] == 0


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


def test_supply_tran_follows_each_sources_branch_over_the_window():
    import numpy as np

    import check_analog_em_ir
    bench = ("* tb\nvdd vdd 0 dc 1.8\nvb bmsb 0 pulse(0 1.8 0 1n 1n 5n 10n)\n"
             "xdut bmsb vout vdd 0 tile\n")
    t = np.array([0.0, 1.0, 2.0, 3.0])
    series = {"i(vdd)": np.array([-1e-3, -3e-3, -1e-3, -1e-3]),
              "i(vb)": np.array([0.0, -1e-3, 0.0, 0.0]), "vdd": t * 0}
    pins, into = check_analog_em_ir.supply_tran(
        bench, ["bmsb", "vout", "vdd", "0"], ["bmsb", "vout", "vdd", "vss"],
        series, emirlib.trapezoid_weights(t))
    assert set(pins) == {"bmsb", "vdd"}
    assert pins["vdd"]["peak"] == pytest.approx(3.0)
    assert pins["vdd"]["mean"] == pytest.approx(
        (0.5 * 1 + 3 + 1 + 0.5 * 1) / 3)
    assert into["peak"] == pytest.approx(4.0)
    assert into["mean"] == pytest.approx((0.5 * 1 + 4 + 1 + 0.5 * 1) / 3)
