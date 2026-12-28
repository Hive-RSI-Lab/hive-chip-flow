#!/usr/bin/env python
"""check_analog_em_ir.py - the ade `em_ir` gate: electromigration and static
IR drop on the extracted layout (issue #120).

    check_analog_em_ir.py --workspace DIR [--block NAME] [--timeout SEC] [--out FILE]

Regenerates the GDS fresh (layout_gen.build(), as pex_sim does) and extracts
it with magic, parasitics on and extresist's FastHenry geometry written too
(layoutlib.run_magic_extract(geometry=True)): `<top>.pex.spice` has every
wire as resistors between `<net>.tN`/`<net>.nN` nodes, `<top>.fh` the same
wires as segments with a width and a layer thickness.

Then it runs the block's operating-point bench, `tb/<block>_emir_tb.cir` or
`layout_ref/<block>_emir_tb.cir`, on that netlist at every corner of the
spec's sweep (sim_run.spec_sweep, the corners sim_pvt runs). The bench sets
the block at its heaviest DC state - the code, the bias, the load that draws
the most supply current - and instantiates it as `xdut`; it has no .control
block, the gate adds `op` and `print all`. It takes the same tokens as the
pex_sim bench ({pdk}, {extracted}, {corner}, {res_corner}, {mim_corner},
{temp_c}, {vdd}).

From each operating point (emirlib.py has the detail):
  EM, wires and cuts, against engine/reference/em_limits.yaml (the GF180MCU
    DRM's DC limits at 125 C; never edited per block). Each net is first
    held to a bound that needs no position from magic's FastHenry file: the
    current into the net over its narrowest metal width, and over one cut.
    A net inside that passes outright. A net over it is solved segment by
    segment (each metal segment's |I|/width) and its cut arrays are counted
    on the GDS (each array of the net charged with every current that can
    cross it, shared by its cuts; another net's cuts are never charged);
    either over its limit is a finding. An array of the net that no
    extracted node is near is charged with the net's whole current. Each
    array is judged once more by what the drawn net has on each side of it:
    one over its limit is held to the most it can carry, and one charged with
    less than must cross it is held to that. Current that changes layer
    where no cut of its own net is drawn is a finding too (em_cut_unplaced).
  IR, each supply rail's worst |V(node) - V(pin)| over its extracted nodes,
    against spec.yaml's `ir_drop_mv` (default 2 % of supply.vdd). The rails
    are spec.yaml's `ir_rails`, else the block's pins named like a key of
    `supply` or vss/gnd. A block with no supply pin (a passive ladder) sets
    `ir_rails: []`: EM alone is checked and the report's `ir_checked` is
    false; with no rail found and no such line, the gate refuses.

  Resistors (issue #268), each PDK resistor instance: its body current
    (`@b.xdut.<inst>.brb[i]`) over its drawn width against em_limits.yaml's
    `resistors:` body limit (PRES.8/LRES.8/HRES.11/PL.10, 1 mA/um; null
    for the diffusion and nwell ones, reported unrated), and the current
    through each head's contact row (found on the GDS) per contact.

  Whole nets (issue #710): extresist leaves a net it finds short in one
    piece, with no resistor to read a current off. Each device terminal on
    such a net gets a 0 V source in the simulated netlist, whose branch
    current is the terminal's. A net whose current fits the narrowest wire
    and one cut passes on that; any other is followed on the GDS, each cut
    array and each narrow line across its metal charged with the terminals
    on the side of it away from the net's label (emwhole.py). Over a limit,
    or not to be followed, it is an `em_net_unsplit` finding that names the
    net. Every whole net that carries current is listed in the corner's
    `unsplit_nets` ({net, mA, ratio to its limit, traced}). Its IR drop is
    not seen: a supply rail left whole reads 0 V.

  Drawn widths (issue #780): the width magic's FastHenry file gives a wire
    can be several times the metal drawn there. So every net it splits that
    carries more than the narrowest wire takes is also followed on the GDS,
    and each narrow line across its metal is charged the way a whole net's
    is. Over the limit, or not to be followed, it is an `em_wire_over`
    finding with the drawn width and place; the corner's `drawn_wires`
    lists the nets as `unsplit_nets` does. A wire has to pass both ways.

Each corner also records `supply_ma`, the current (mA) the bench's
top-level voltage sources deliver into each pin they drive, and the report
its `supply_ma_worst` per pin ({ma, corner}, the largest |mA|):
check_top_harden loads the tile's power feed to the macro with it (#700).
With a transient bench (below) each corner's `tran` also records the same
currents over the window, `supply_ma` per pin as {mean, rms, peak} (of
|mA|) and `supply_return_ma`, those of the current the sources put into the
block at each timepoint (the sum of each pin's positive delivery: what the
block's ground carries out), and the report its `supply_tran_worst` ({pins:
{pin: {mean, rms, peak}}, return: {...}}, each the largest over corners):
check_top_harden judges the feed's wires and vias at the pulsed rules'
current of these and its drop at their peak.

A block whose current is not DC also has `<block>_emir_tran_tb.cir` (same
tokens and xdut, a `.tran` line, no .control): run through whole periods
of its heaviest steady activity (tstart past the settling), max step at
most the fastest edge / 25. Every wire, cut, body and head row is then held
over the window to em_limits.yaml's `pulsed:` rules: mean |I|, I_rms and
the duty-scaled I_peak, each against the DC limit (the derating is stated
there). A resistor's bulk terminal (its well or substrate pin), and both
heads of a dummy resistor (both on one net), carry only the body's
displacement current or a strap's own drop, and magic writes them at the
device: they are handed on along the extracted resistors, never refused
for distance (emirlib.handed_on_nodes). So is a MOS's bulk terminal, and
the deviceless well or substrate pieces magic splits off between such
terminals, far from any metal of the net (emirlib.body_nodes).

Findings: em_wire_over, em_cut_over, ir_drop_over, em_res_body_over,
em_res_contact_over, em_net_unsplit (operating point and transient), and in
the transient em_wire_over / em_cut_over / em_res_body_over /
em_res_contact_over (average) with their _rms and _peak forms
(em_wire_rms_over, em_cut_peak_over, em_res_body_rms_over, ...). A
bench that is missing, has a .control block, or has no `xdut`, a rail the
block does not have, a current magic's geometry cannot place, a resistor
ngspice gives no body current for, a terminal on a whole net it gives no
current for, or a cut magic puts where the GDS draws none: each is a
refusal (exit 2), never a pass.
"""
from __future__ import annotations

import argparse
import copy
import functools
import re
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ENGINE = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))
import checklib  # noqa: E402
import emirlib  # noqa: E402
import emwhole  # noqa: E402
import layoutlib  # noqa: E402
import layout_gen  # noqa: E402
import sim_run  # noqa: E402
import speclib  # noqa: E402
from checklib import CheckError  # noqa: E402

SCRIPT = "check_analog_em_ir"
CHECK = "em_ir"
DEFAULT_TIMEOUT = 120.0
IR_DEFAULT_PCT = 2.0
INST = "xdut"


def find_bench(ws: Path, block: str) -> Path:
    for base in (ws / "tb", ws / "layout_ref"):
        cir = base / f"{block}_emir_tb.cir"
        if cir.is_file():
            return cir
    raise CheckError(
        f"no em_ir bench for {block!r}: looked for tb/{block}_emir_tb.cir "
        f"and layout_ref/{block}_emir_tb.cir. Write one (the bench-writer): "
        "the block at its heaviest DC state, instantiated as xdut, no "
        ".control block - a gate with nothing to run is a refusal")


def dut_line(bench_text: str) -> tuple[list[str], str]:
    """(outer nodes, subckt) of the bench's `xdut` instance."""
    for line in emirlib._logical_lines(bench_text):
        tok = line.split()
        if tok and tok[0].lower() == INST:
            nodes = [t for t in tok[1:] if "=" not in t]
            if len(nodes) < 2:
                break
            return nodes[:-1], nodes[-1]
    raise CheckError(f"the em_ir bench has no `{INST} <nodes> <subckt>` line: "
                     "the gate reads the block's currents through that "
                     "instance")


def _with_control(bench_text: str, tail: str, what: str) -> str:
    if re.search(r"^\s*\.control\b", bench_text, re.M | re.I):
        raise CheckError(f"the em_ir {what} bench has a .control block: leave "
                         "it out, the gate adds the analysis and the output "
                         "it reads")
    m = list(re.finditer(r"^\s*\.end\s*$", bench_text, re.M | re.I))
    if not m:
        return bench_text.rstrip("\n") + "\n" + tail + ".end\n"
    at = m[-1].start()
    return bench_text[:at] + tail + bench_text[at:]


# significant digits of the op print (with_op)
NUMDGT = 12


def with_op(bench_text: str, probes=()) -> str:
    """The op bench with `op`, `print all` (every node voltage) and a print
    of each resistor body current probe, at NUMDGT significant digits.
    ngspice's default 6 leaves a node voltage good to about 1 uV, and
    injections() turns that into the current of each extracted resistor:
    over a few ohms of well or strap it is tens of nA of rounding, enough
    to give a node with no device on it a current above I_FLOOR_A and so a
    position to defend. At 12 digits the rounding is a few pA."""
    prints = "".join(f"print {p}\n" for p in probes)
    return _with_control(
        bench_text, f".control\nset noaskquit\nset numdgt={NUMDGT}\nop\n"
        "print all\n" + prints
        + ".endc\n", "op")


def find_tran_bench(ws: Path, block: str):
    """The optional transient bench (issue #268), or None."""
    for base in (ws / "tb", ws / "layout_ref"):
        cir = base / f"{block}_emir_tran_tb.cir"
        if cir.is_file():
            return cir
    return None


def with_tran(bench_text: str, raw_name: str, probes=()) -> str:
    """The transient bench with every vector (and each body probe) saved
    and written as a binary raw file. The bench's own `.tran` line sets the
    window: it must cover whole periods of the pulsed currents."""
    if not re.search(r"^\s*\.tran\b", bench_text, re.M | re.I):
        raise CheckError("the em_ir transient bench has no .tran line: it "
                         "sets the window the pulsed currents are averaged "
                         "over")
    save = " ".join(["all", *probes])
    return _with_control(
        bench_text, ".control\nset noaskquit\nset filetype=binary\n"
        f"save {save}\nrun\nwrite {raw_name}\n.endc\n", "transient")


def ir_limit_v(spec: dict | None) -> tuple[float, str]:
    if spec is not None and spec.get("ir_drop_mv") is not None:
        return float(spec["ir_drop_mv"]) * 1e-3, "spec.yaml ir_drop_mv"
    vdd = ((spec or {}).get("supply") or {}).get("vdd")
    if isinstance(vdd, bool) or not isinstance(vdd, (int, float)):
        raise CheckError("spec.yaml has neither ir_drop_mv nor a numeric "
                         "supply.vdd to take the default IR bound from - run "
                         "spec_lint first")
    return vdd * IR_DEFAULT_PCT / 100.0, f"{IR_DEFAULT_PCT:g} % of supply.vdd"


def rails_of(spec: dict | None, pins: list[str]) -> list[str]:
    low = {p.lower(): p for p in pins}
    if spec is not None and spec.get("ir_rails") is not None:
        rails = [str(r) for r in spec["ir_rails"]]
        missing = [r for r in rails if r.lower() not in low]
        if missing:
            raise CheckError(f"spec.yaml ir_rails names {missing}, which the "
                             f"block's pins {pins} do not have")
        return [low[r.lower()] for r in rails]
    names = {k.lower() for k in ((spec or {}).get("supply") or {})}
    names |= {"vss", "gnd"}
    rails = [low[n] for n in low if n in names]
    if not rails:
        raise CheckError(
            f"no supply rail among the block's pins {pins}: name them in "
            "spec.yaml's ir_rails, or set `ir_rails: []` if the block has "
            "no supply pin at all (a passive ladder): EM is then checked "
            "alone and the report says IR was not")
    return rails


def cut_rater(tracer_of, rnodes, limits):
    """A function (cluster, net, node, resistors, volts, weights) -> what
    that cut array carries a cut on the drawn net, by what lies on each side
    of it (emwhole.bounds), as (mean |A|, rms, peak); None to keep `node`,
    what the nodes near it charge it with (emirlib.cut_charges), in the same
    form. A node charge cannot tell a via the current passes by from one it
    all goes through, so an array it puts over its limit is held to the most
    the drawing lets it carry, and one it charges with less than must cross
    it to that. Where the drawing does not settle the most or the least, the
    node charge stands. The caller holds a cut to its layer's tightest limit,
    so what is read against the array's own (a contact on diffusion takes
    more than one on poly) is given at the same share of the layer's."""
    traced, rated, held = {}, {}, {}

    def drawn(net, resistors, volts, weights):
        """[(least, most, Spot)] of the net's cut arrays, as shares of what
        each may carry, the least three times (mean, rms, peak); [] when it
        cannot be followed."""
        if net not in traced:
            try:
                tracer = tracer_of()
                places = tracer.node_places(net, rnodes)
                traced[net] = places, [
                    s for s in tracer.spots(net, {}, 0.0, places)
                    if s.cuts is not None]
            except emirlib.EmirError:
                traced[net] = None
        if traced[net] is None:
            return []
        places, spots = traced[net]
        if net not in rated or rated[net][0] is not volts:
            rows = emwhole.node_rows(net, [r for r in resistors if r[2] > 0],
                                     volts, places)
            rated[net] = volts, [
                (tuple(v / s.limit for v in low or (0.0,) * 3),
                 most / s.limit, s)
                for s, most, low in (emwhole.bounds(
                    rows, spots, weights, limits) if rows else ())]
        return rated[net][1]

    def rate(c, net, node, resistors, volts, weights=None):
        # current put on a tap through the substrate is on no drawn wire, and
        # an array that may be another net's too is not this net's to judge
        if c.tap or net.lower() not in (c.owners or ()):
            return None
        found = drawn(net, resistors, volts, weights)
        if not found:
            return None
        key = net, tuple(c.gds), c.box, c.cuts
        if key not in held:
            held[key] = [k for k, (_l, _m, s) in enumerate(found)
                         if emwhole.cut_gds(s.layer) == tuple(c.gds)
                         and c.holds(s.box, s.cuts)]
        mine = [found[k] for k in held[key]]
        if not mine:
            return None
        lim = limits["cuts"][c.gds]["limit"]
        ratio = emwhole.one(node, weights, limits) / lim
        least = max((low for low, _m, _s in mine),
                    key=lambda low: emwhole.one(low, weights, limits))
        if emwhole.one(least, weights, limits) > ratio:
            # the larger of each, so no rule reads less than the node
            # charge alone gives it
            return tuple(max(n, v * lim) for n, v in zip(node, least))
        if ratio <= 1.0 or sum(s.cuts for _l, _m, s in mine) < c.cuts:
            return None
        most = max(m for _l, m, _s in mine)
        return tuple(v * most / ratio for v in node) if most < ratio else None

    return rate


def _settled(c, net, node_ratio, ratio):
    return {"net": net, "gds": list(c.gds), "cuts": c.cuts,
            "box_um": [round(v, 3) for v in c.box],
            "node_ratio": round(node_ratio, 4), "ratio": round(ratio, 4)}


def unplaced(orphans, corner_name, rel_gds, topcell, when=""):
    """One finding for each layer change no cut of its own net answers
    for."""
    worst = {}
    for o in orphans:
        key = o["net"], tuple(o["at"])
        if o.get("unplaced") and o["amps"] > worst.get(
                key, {"amps": 0.0})["amps"]:
            worst[key] = o
    return [checklib.violation(
        CHECK, "error", rel_gds, topcell, "em_cut_unplaced",
        [net, corner_name, f"{x:.2f},{y:.2f}"],
        f"{net} @ {corner_name}{when}: {o['amps'] * 1e3:.3g} mA changes "
        f"layer near ({x:.2f}, {y:.2f}) um ({o['what']}) and no cut within "
        f"{emirlib.FOLD_REACH_UM:g} um is drawn on this net, so no cut was "
        "checked for it", "emirlib", net=net, x_um=x, y_um=y,
        amps=o["amps"]) for (net, (x, y)), o in sorted(worst.items())]


def analyse(corner_name, volts, fh, rnodes, resistors, clusters0, limits,
            rails, ir_v, rel_gds, topcell, bulk=frozenset(), rate=None):
    """(violations, facts) of one operating point. `rate` (cut_rater) has
    the last word on an array only one net's nodes charge, or that no node
    charge reached (emirlib.uncharged)."""
    inj = emirlib.injections(resistors, volts)
    nets = sorted({emirlib.base_net(n) for n in inj})
    bounds, violations, orphans, worst = [], [], [], {"wire": None, "cut": None}
    clusters = copy.deepcopy(clusters0)
    for name in nets:
        b = emirlib.net_bound(name, inj, fh.get(name), limits)
        if b["i_total"] < emirlib.I_FLOOR_A:
            continue
        bounds.append(b)
        if b["wire_ratio"] <= 1.0 and b["cut_ratio"] <= 1.0:
            continue
        net = fh[name]
        placed, _folded = emirlib.place(net, inj, rnodes, resistors, volts,
                                        bulk=bulk)
        segs, leftover = emirlib.solve_net(net, placed, limits)
        if leftover > max(emirlib.I_FLOOR_A, 1e-3 * b["i_total"]):
            raise CheckError(
                f"at {corner_name}: {leftover:.3g} A of net {name} lands on "
                "a piece of it magic's geometry does not join to its port")
        b["tier"] = 2
        if b["wire_ratio"] > 1.0:
            ww = emirlib.worst_wire(segs, limits)
            if ww and (worst["wire"] is None
                       or ww[1] / ww[2] > worst["wire"][1] / worst["wire"][2]):
                worst["wire"] = ww
            for s, dens, lim in emirlib.wire_over(segs, limits):
                x = (s.xyz_a[0] + s.xyz_b[0]) / 2
                y = (s.xyz_a[1] + s.xyz_b[1]) / 2
                violations.append(checklib.violation(
                    CHECK, "error", rel_gds, topcell, "em_wire_over",
                    [name, corner_name],
                    f"{name} @ {corner_name}: a {s.width:g} um "
                    f"{'/'.join(s.layers)} wire near ({x:.2f}, {y:.2f}) um "
                    f"carries {abs(s.amps) * 1e3:.3g} mA = "
                    f"{dens * 1e-3:.3g} mA/um, over the {lim * 1e-3:.3g} "
                    "mA/um DC limit: widen it",
                    "emirlib", x_um=round(x, 3), y_um=round(y, 3),
                    width_um=s.width, amps=abs(s.amps)))
        if b["cut_ratio"] > 1.0:
            orphans += emirlib.assign_cuts(net, segs, placed, clusters,
                                           limits, cap=b["i_total"])
            for c in emirlib.uncharged(name, clusters,
                                       lambda c: name in c.nets):
                c.amps += b["i_total"]
                c.nets.add(name)
    violations += unplaced(orphans, corner_name, rel_gds, topcell)
    settled = []
    for c in [c for cl in clusters.values() for c in cl]:
        if rate is None or len(c.nets) != 1:
            continue
        [name] = c.nets
        per = c.amps / max(c.cuts, 1)
        drawn = rate(c, name, (per,) * 3, resistors, volts)
        if drawn is not None:
            lim = limits["cuts"][c.gds]["limit"]
            if max(per, drawn[0]) > lim:
                settled.append(_settled(c, name, per / lim, drawn[0] / lim))
            c.amps = drawn[0] * c.cuts
    for c, per, lim in emirlib.cuts_over(clusters, limits):
        name = ",".join(sorted(c.nets))
        violations.append(checklib.violation(
            CHECK, "error", rel_gds, topcell, "em_cut_over",
            [name, corner_name, f"{c.gds[0]}/{c.gds[1]}"],
            f"{name} @ {corner_name}: the {c.cuts}-cut array on GDS layer "
            f"{c.gds[0]}/{c.gds[1]} at ({c.box[0]:.2f}, {c.box[1]:.2f})-"
            f"({c.box[2]:.2f}, {c.box[3]:.2f}) um carries "
            f"{c.amps * 1e3:.3g} mA, {per * 1e3:.3g} mA a cut, over the "
            f"{lim * 1e3:.3g} mA DC limit: draw more cuts there",
            "emirlib", box_um=[round(v, 3) for v in c.box], cuts=c.cuts,
            amps=c.amps))
    wc = emirlib.worst_cut(clusters, limits)
    if wc:
        worst["cut"] = wc
    ir = emirlib.ir_drops(volts, rails)
    for rail in rails:
        drop, node = ir.get(rail, (0.0, rail))
        if drop > ir_v:
            violations.append(checklib.violation(
                CHECK, "error", rel_gds, topcell, "ir_drop_over",
                [rail, corner_name],
                f"{rail} @ {corner_name}: {drop * 1e3:.3g} mV from the pin "
                f"to {node}, over the {ir_v * 1e3:.3g} mV bound: widen the "
                "rail or feed it from more sides", "emirlib",
                drop_mv=round(drop * 1e3, 4), node=node))
    top = sorted(bounds, key=lambda b: -max(b["wire_ratio"], b["cut_ratio"]))
    facts = {
        "nets": [{k: (round(v, 4) if isinstance(v, float) and k.endswith("ratio")
                      else v) for k, v in b.items()} for b in top[:8]],
        "ir_mv": {r: round(ir.get(r, (0.0, r))[0] * 1e3, 4) for r in rails},
        "ir_node": {r: ir.get(r, (0.0, r))[1] for r in rails},
        "worst_wire": None if worst["wire"] is None else {
            "net": worst["wire"][0].net, "mA_per_um": worst["wire"][1] * 1e-3,
            "limit": worst["wire"][2] * 1e-3},
        "worst_cut": None if worst["cut"] is None else {
            "gds": list(worst["cut"][0].gds), "cuts": worst["cut"][0].cuts,
            "mA_per_cut": worst["cut"][1] * 1e3,
            "limit": worst["cut"][2] * 1e3},
        "cuts_located_off_magic": orphans,
        "cuts_settled_on_the_drawing": settled,
    }
    return violations, facts


RULE_WORDS = {"": "DC/average", "_rms": "RMS", "_peak": "duty-scaled peak"}


def _hits(stats, limit, limits, tran):
    """[(kind suffix, ratio)] of the rules `stats` breaks against `limit`;
    an op has one rule, the DC one."""
    if not tran:
        return ([("", stats[0] / limit)] if stats[0] > limit else [])
    return emirlib.pulsed_hits(*stats, limit, limits)[0]


def _amount(stats, suffix, tran):
    """The current a finding names: |I| (op), the mean, rms or peak."""
    if not tran:
        return "carries", stats[0]
    return {"": ("carries on average", stats[0]),
            "_rms": ("carries an RMS", stats[1]),
            "_peak": ("peaks at", stats[2])}[suffix]


def check_resistors(corner_name, cur, insts, heads, limits, rel_gds,
                    topcell, weights=None):
    """(violations, facts) of the PDK resistors at one corner: each body's
    |I|/W against its em_limits.yaml body limit, and each head row's
    current per contact (issue #268). `cur` is {instance: body current},
    a number (op) or a series (transient, with its trapezoid `weights`)."""
    import numpy as np

    tran = weights is not None
    violations, bodies, unrated = [], [], []
    for r in insts:
        if r.name not in cur:
            raise CheckError(f"at {corner_name}: ngspice gave no body current "
                             f"for resistor {r.name} ({r.model})")
        if r.rule["body"] is None:
            unrated.append(r.name)
            continue
        st = emwhole.three(cur[r.name], weights)
        limit = r.rule["body"] * r.width_um * 1e-6
        bodies.append({"inst": r.name, "model": r.model,
                       "width_um": round(r.width_um, 4),
                       "ratio": round(max(st[0], emirlib.pulsed_stat(
                           *st, limits) if tran else 0.0) / limit, 4)})
        for suffix, ratio in _hits(st, limit, limits, tran):
            word, amps = _amount(st, suffix, tran)
            violations.append(checklib.violation(
                CHECK, "error", rel_gds, topcell, f"em_res_body{suffix}_over",
                [r.name, corner_name],
                f"{r.name} @ {corner_name}: the {r.width_um:g} um wide "
                f"{r.model} body {word} {amps * 1e3:.3g} mA = "
                f"{amps / (r.width_um * 1e-6) * 1e-3:.3g} mA/um, over its "
                f"{RULE_WORDS[suffix]} limit ({r.rule['rule']}: "
                f"{r.rule['body'] * 1e-3:.3g} mA/um DC"
                f"{', pulsed: em_limits.yaml' if suffix else ''}): widen "
                "the resistor, lengthening it in step to keep its value",
                "emirlib", inst=r.name, model=r.model,
                width_um=r.width_um, amps=amps, ratio=round(ratio, 4)))
    by_key = {}
    for r in insts:
        if r.rule["head"] is None:
            continue
        a = np.abs(cur[r.name]) if tran else abs(float(cur[r.name]))
        by_key[r.key] = a if r.key not in by_key else np.maximum(by_key[r.key], a)
    worst_head = None
    for h in heads:
        total = emirlib.head_current(h, by_key)
        st = emwhole.three(total, weights)
        if st[2] < emirlib.I_FLOOR_A:
            continue
        if not h["cuts"]:
            raise CheckError(
                f"at {corner_name}: the {h['model']} shape at "
                f"({h['box'][0]:.2f}, {h['box'][1]:.2f}) um carries "
                f"{st[2] * 1e3:.3g} mA and the GDS draws no contact in it: "
                "its heads cannot be checked")
        n = min(h["cuts"])
        per = tuple(v / n for v in st)
        ratio = max(per[0], emirlib.pulsed_stat(*per, limits)
                    if tran else 0.0) / h["limit"]
        if worst_head is None or ratio > worst_head["ratio"]:
            worst_head = {"model": h["model"], "box_um": h["box"],
                          "cuts": n, "mA_per_cut": round(per[0] * 1e3, 6),
                          "limit_mA": h["limit"] * 1e3,
                          "ratio": round(ratio, 4)}
        for suffix, rr in _hits(per, h["limit"], limits, tran):
            word, amps = _amount(per, suffix, tran)
            b = h["box"]
            violations.append(checklib.violation(
                CHECK, "error", rel_gds, topcell,
                f"em_res_contact{suffix}_over",
                [h["model"], corner_name, f"{b[0]:.2f},{b[1]:.2f}"],
                f"{h['model']} @ {corner_name}: the {n}-contact head row of "
                f"the resistor at ({b[0]:.2f}, {b[1]:.2f})-({b[2]:.2f}, "
                f"{b[3]:.2f}) um {word} {amps * 1e3:.3g} mA a contact, over "
                f"the {RULE_WORDS[suffix]} limit of {h['cut']} "
                f"({h['limit'] * 1e3:.3g} mA DC): draw more contacts in "
                "the head (widen it)", "emirlib", box_um=b, cuts=n,
                amps=amps * n, ratio=round(rr, 4)))
    bodies.sort(key=lambda b: -b["ratio"])
    return violations, {"bodies": bodies[:6], "worst_head": worst_head,
                        "unrated": unrated}


def check_unsplit(corner_name, currents, tracer_of, limits, rel_gds, topcell,
                  weights=None):
    """(violations, facts) of the nets extresist left whole at one corner
    (issue #710; emwhole.py has the method). `currents` is Taps.currents();
    `tracer_of()` gives the emwhole.Tracer of the layout, built when a net
    first needs it."""
    violations, facts = [], []
    when = "" if weights is None else " in the transient"
    for net, rows in sorted(currents.items()):
        amps = emwhole.stat(emwhole.whole_current(rows), weights, limits)
        if amps < emirlib.I_FLOOR_A:
            continue
        fact = {"net": net, "mA": round(amps * 1e3, 6), "traced": False,
                "ratio": round(emwhole.plain_ratio(amps, limits), 4)}
        facts.append(fact)
        if fact["ratio"] <= 1.0:
            continue
        said = (f"net {net} @ {corner_name}: magic drew it as one node with "
                f"no wire resistor, and it carries {amps * 1e3:.3g} mA{when}")
        try:
            spots = tracer_of().spots(net, emwhole.device_keys(rows), amps)
        except emirlib.EmirError as exc:
            fact["untraced"] = str(exc)
            violations.append(checklib.violation(
                CHECK, "error", rel_gds, topcell, "em_net_unsplit",
                [net, corner_name],
                f"{said}, more than the narrowest wire or one cut takes, and "
                f"it cannot be followed on the GDS: {exc}", "emirlib",
                net=net, amps=amps, ratio=fact["ratio"]))
            continue
        rated = emwhole.judge(rows, spots, weights, limits)
        fact.update(traced=True, ratio=round(rated[0][0], 4) if rated else 0.0)
        over = [r for r in rated if r[0] > 1.0]
        if not over:
            continue
        ratio, i, s = over[0]
        b = s.box
        what = (f"the {s.width_um:g} um wide {s.layer}" if s.cuts is None
                else f"the {s.cuts} {s.layer} cut{'s' * (s.cuts > 1)}")
        fix = ("widen the wire" if s.cuts is None else "draw more cuts")
        violations.append(checklib.violation(
            CHECK, "error", rel_gds, topcell, "em_net_unsplit",
            [net, corner_name],
            f"{said}: {what} at ({b[0]:.2f}, {b[1]:.2f})-({b[2]:.2f}, "
            f"{b[3]:.2f}) um can carry {i * 1e3:.3g} mA of it, over the "
            f"{s.limit * 1e3:.3g} mA it is rated for"
            f"{' and is on a loop or slanted, so charged with all of it' * (s.sides is None)}"
            f": {fix}", "emirlib", net=net, amps=amps, box_um=b,
            layer=s.layer, ratio=round(ratio, 4),
            spots=[{"layer": o.layer, "box_um": o.box, "mA": round(j * 1e3, 6),
                    "limit_mA": round(o.limit * 1e3, 6), "ratio": round(r, 4)}
                   for r, j, o in over[:8]]))
    return violations, sorted(facts, key=lambda f: -f["ratio"])


def check_drawn_wires(corner_name, resistors, volts, rnodes, tracer_of,
                      limits, rel_gds, topcell, weights=None):
    """(violations, facts) of the wires of the nets extresist split, at
    their drawn width (issue #780; emwhole.py has the method). analyse()
    takes a wire's width from magic's FastHenry file, which can name one
    several times wider than the metal. The current of each extracted node
    comes from the wire `resistors` and `volts`, its place from `rnodes`;
    the rest is as in check_unsplit."""
    violations, facts = [], []
    when = "" if weights is None else " in the transient"
    by_net = {}
    for r in resistors:
        if r[2] > 0:
            by_net.setdefault(emirlib.base_net(r[0]), []).append(r)
    for net, mine in sorted(by_net.items()):
        rows = emwhole.node_rows(net, mine, volts)
        amps = emwhole.stat(emwhole.whole_current(rows), weights, limits)
        if amps < emirlib.I_FLOOR_A:
            continue
        fact = {"net": net, "mA": round(amps * 1e3, 6), "traced": False,
                "ratio": round(emwhole.plain_wire_ratio(amps, limits), 4)}
        facts.append(fact)
        if fact["ratio"] <= 1.0:
            continue
        said = f"{net} @ {corner_name}: "
        try:
            tracer = tracer_of()
            places = tracer.node_places(net, rnodes)
            rows = emwhole.node_rows(net, mine, volts, places)
            if not rows:
                raise emirlib.EmirError("no extracted node is on its wires")
            spots = tracer.spots(net, {}, amps, places)
        except emirlib.EmirError as exc:
            fact["untraced"] = str(exc)
            violations.append(checklib.violation(
                CHECK, "error", rel_gds, topcell, "em_wire_over",
                [net, corner_name],
                f"{said}the net carries {amps * 1e3:.3g} mA{when}, more than "
                f"the narrowest wire takes, and its wires cannot be measured "
                f"on the GDS: {exc}", "emirlib", net=net, amps=amps,
                ratio=fact["ratio"]))
            continue
        rated = emwhole.judge(rows, [s for s in spots if s.cuts is None],
                              weights, limits)
        # no spot: every wire takes the net's whole current, so none is rated
        fact.update(traced=True,
                    ratio=round(rated[0][0], 4) if rated else None)
        over = [r for r in rated if r[0] > 1.0]
        if not over:
            continue
        ratio, i, s = over[0]
        b = s.box
        violations.append(checklib.violation(
            CHECK, "error", rel_gds, topcell, "em_wire_over",
            [net, corner_name],
            f"{said}the {s.width_um:g} um wide {s.layer} drawn at "
            f"({b[0]:.2f}, {b[1]:.2f})-({b[2]:.2f}, {b[3]:.2f}) um can carry "
            f"{i * 1e3:.3g} mA{when}, over the {s.limit * 1e3:.3g} mA it is "
            f"rated for"
            f"{' (it is on a loop or slanted, so charged with all the net carries)' * (s.sides is None)}"
            ": widen it", "emirlib", net=net, amps=i, box_um=b,
            layer=s.layer, width_um=s.width_um, ratio=round(ratio, 4),
            spots=[{"layer": o.layer, "box_um": o.box,
                    "width_um": o.width_um, "mA": round(j * 1e3, 6),
                    "limit_mA": round(o.limit * 1e3, 6), "ratio": round(r, 4)}
                   for r, j, o in over[:8]]))
    return violations, sorted(facts, key=lambda f: -(f["ratio"] or 0.0))


def _series_of(names, arr):
    """({lowercased vector: series}, time) of a raw file: `v(x)` as `x`
    (what `print all` names it), `i(@b...)` as the probe `@b...`. A source's
    branch current keeps its `i(x)` name: stripped, `i(vdd)` would overwrite
    the voltage of node vdd."""
    out, t = {}, None
    for j, n in enumerate(names):
        if n == "time":
            t = arr[:, j]
        elif n.startswith("v(") and n.endswith(")"):
            out[n[2:-1]] = arr[:, j]
        elif n.startswith("i(@") and n.endswith(")"):
            out[n[2:-1]] = arr[:, j]
        else:
            out[n] = arr[:, j]
    if t is None:
        raise CheckError("the transient raw file has no time vector")
    return out, t


def analyse_tran(corner_name, t, volts, fh, rnodes, resistors, clusters0,
                 limits, rel_gds, topcell, bulk=frozenset(), rate=None):
    """(violations, facts) of one transient: each net's and cut array's
    mean, RMS and duty-scaled peak current against em_limits.yaml's pulsed
    rules (issue #268). Tier one holds each net's pulsed_stat of its
    i_total(t) to the DC bound; a net over it is solved at every timepoint
    (one factorised system per net), its cuts charged per timepoint. `rate`
    is as in analyse()."""
    import numpy as np

    w = emirlib.trapezoid_weights(t)
    T = len(t)
    inj = emirlib.injections(resistors, volts)
    nets = sorted({emirlib.base_net(n) for n in inj})
    bounds, violations, orphans = [], [], {}
    charge = {}                       # id(cluster) -> [cluster, series, nets]
    clusters = copy.deepcopy(clusters0)
    worst = None
    for name in nets:
        mine = {n: np.broadcast_to(np.asarray(a, dtype=float), (T,))
                for n, a in inj.items() if emirlib.base_net(n) == name}
        i_t = sum(np.maximum(a, 0.0) for a in mine.values())
        st = emwhole.three(i_t, w)
        if st[2] < emirlib.I_FLOOR_A:
            continue
        b = emirlib.net_bound(name, inj, fh.get(name), limits,
                              i_total=emirlib.pulsed_stat(*st, limits))
        b.update(i_mean=st[0], i_rms=st[1], i_peak=st[2])
        bounds.append(b)
        if b["wire_ratio"] <= 1.0 and b["cut_ratio"] <= 1.0:
            continue
        b["tier"] = 2
        net = fh[name]
        system = emirlib.NetSystem(net, limits)
        vnet = {n: np.broadcast_to(np.asarray(v, dtype=float), (T,))
                for n, v in volts.items() if emirlib.base_net(n) == name}
        cache, placements = {}, []
        for k in range(T):
            pk, _f = emirlib.place(
                net, {n: float(a[k]) for n, a in mine.items()}, rnodes,
                resistors, {n: float(v[k]) for n, v in vnet.items()}, cache,
                bulk)
            placements.append(pk)
        amps, leftover = system.solve_many(placements)
        bad = leftover > np.maximum(emirlib.I_FLOOR_A, 1e-3 * i_t)
        if bad.any():
            k = int(np.argmax(bad))
            raise CheckError(
                f"at {corner_name}, t = {t[k]:.4g} s: {leftover[k]:.3g} A of "
                f"net {name} lands on a piece of it magic's geometry does "
                "not join to its port")
        if b["wire_ratio"] > 1.0:
            mean, rms, peak = emirlib.wave_stats(amps, w)
            for s, i in zip(system.segs(np.ones(len(system.edges))),
                            range(len(system.edges))):
                hit = emirlib._wire_density(s, limits)
                if hit is None:
                    continue
                per_a, lim = hit
                sst = (mean[i] * per_a, rms[i] * per_a, peak[i] * per_a)
                ratio = emirlib.pulsed_stat(*sst, limits) / lim
                if worst is None or ratio > worst["ratio"]:
                    worst = {"net": name, "width_um": s.width,
                             "mA_per_um_mean": sst[0] * 1e-3,
                             "mA_per_um_rms": sst[1] * 1e-3,
                             "mA_per_um_peak": sst[2] * 1e-3,
                             "limit": lim * 1e-3, "ratio": round(ratio, 4)}
                for suffix, rr in _hits(sst, lim, limits, True):
                    word, dens = _amount(sst, suffix, True)
                    x = (s.xyz_a[0] + s.xyz_b[0]) / 2
                    y = (s.xyz_a[1] + s.xyz_b[1]) / 2
                    violations.append(checklib.violation(
                        CHECK, "error", rel_gds, topcell,
                        "em_wire_over" if not suffix
                        else f"em_wire{suffix}_over",
                        [name, corner_name, f"{x:.2f},{y:.2f}"],
                        f"{name} @ {corner_name} (transient): a {s.width:g} "
                        f"um {'/'.join(s.layers)} wire near ({x:.2f}, "
                        f"{y:.2f}) um {word} {dens * 1e-3:.3g} mA/um, over "
                        f"its {RULE_WORDS[suffix]} limit ({lim * 1e-3:.3g} "
                        "mA/um DC, derated as em_limits.yaml's pulsed: "
                        "says): widen it",
                        "emirlib", x_um=round(x, 3), y_um=round(y, 3),
                        width_um=s.width, density_mA_per_um=dens * 1e-3,
                        ratio=round(rr, 4)))
        if b["cut_ratio"] > 1.0:
            ctx = {}
            for k in range(T):
                if i_t[k] < emirlib.I_FLOOR_A:
                    continue
                ch, orph = emirlib.cut_charges(
                    net, system.segs(amps[:, k]), placements[k], clusters,
                    limits, ctx)
                for o in orph:
                    key = o["net"], tuple(o["at"]), o["what"]
                    if (key not in orphans or o.get("unplaced")
                            and o["amps"] > orphans[key]["amps"]):
                        orphans[key] = o
                for cid, (c, a) in ch.items():
                    row = charge.setdefault(cid, [c, np.zeros(T), set()])
                    row[1][k] += min(a, i_t[k])
                    row[2].add(name)
            for c in emirlib.uncharged(
                    name, clusters,
                    lambda c: id(c) in charge and name in charge[id(c)][2]):
                row = charge.setdefault(id(c), [c, np.zeros(T), set()])
                row[1] += i_t
                row[2].add(name)
    violations += unplaced(orphans.values(), corner_name, rel_gds, topcell,
                           " (transient)")
    worst_cut, settled = None, []
    for c, series, cnets in charge.values():
        lim = limits["cuts"][c.gds]["limit"]
        per = emwhole.three(series / max(c.cuts, 1), w)
        ratio = emirlib.pulsed_stat(*per, limits) / lim
        if rate is not None and len(cnets) == 1:
            [nm] = cnets
            drawn = rate(c, nm, per, resistors, volts, w)
            if drawn is not None:
                node, per = ratio, drawn
                ratio = emirlib.pulsed_stat(*per, limits) / lim
                if max(node, ratio) > 1.0:
                    settled.append(_settled(c, nm, node, ratio))
        if worst_cut is None or ratio > worst_cut["ratio"]:
            worst_cut = {"gds": list(c.gds), "cuts": c.cuts,
                         "mA_per_cut_mean": per[0] * 1e3,
                         "mA_per_cut_rms": per[1] * 1e3,
                         "mA_per_cut_peak": per[2] * 1e3,
                         "limit": lim * 1e3, "ratio": round(ratio, 4)}
        nm = ",".join(sorted(cnets))
        for suffix, rr in _hits(per, lim, limits, True):
            word, amps = _amount(per, suffix, True)
            violations.append(checklib.violation(
                CHECK, "error", rel_gds, topcell,
                "em_cut_over" if not suffix else f"em_cut{suffix}_over",
                [nm, corner_name, f"{c.gds[0]}/{c.gds[1]}",
                 f"{c.box[0]:.2f},{c.box[1]:.2f}"],
                f"{nm} @ {corner_name} (transient): the {c.cuts}-cut array "
                f"on GDS layer {c.gds[0]}/{c.gds[1]} at ({c.box[0]:.2f}, "
                f"{c.box[1]:.2f})-({c.box[2]:.2f}, {c.box[3]:.2f}) um {word} "
                f"{amps * 1e3:.3g} mA a cut, over its {RULE_WORDS[suffix]} "
                f"limit ({lim * 1e3:.3g} mA DC, derated as em_limits.yaml's "
                "pulsed: says): draw more cuts there", "emirlib",
                box_um=[round(v, 3) for v in c.box], cuts=c.cuts,
                amps=amps * c.cuts, ratio=round(rr, 4)))
    top = sorted(bounds, key=lambda b: -max(b["wire_ratio"], b["cut_ratio"]))
    facts = {
        "window_s": [float(t[0]), float(t[-1])], "timepoints": T,
        "nets": [{k: (round(v, 4) if isinstance(v, float) and k.endswith("ratio")
                      else v) for k, v in b.items()} for b in top[:8]],
        "worst_wire": worst, "worst_cut": worst_cut,
        "cuts_located_off_magic": list(orphans.values()),
        "cuts_settled_on_the_drawing": settled,
    }
    return violations, facts


def check_dut(text, rel_bench, topcell, ref_cell, ref_pins) -> list:
    """The bench's xdut outer nodes, after checking it is the block."""
    outer, cell = dut_line(text)
    if cell.lower() != topcell.lower() and cell.lower() != ref_cell.lower():
        raise CheckError(f"{rel_bench}'s {INST} is a {cell}, not the "
                         f"extracted {topcell}")
    if len(outer) != len(ref_pins):
        raise CheckError(f"{rel_bench}'s {INST} has {len(outer)} nodes; "
                         f"{topcell} has pins {ref_pins}")
    return outer


GROUND_NODES = frozenset({"0", "gnd"})


BRANCH_RE = re.compile(r"^\s*(\S+)#branch\s*=\s*([-+0-9.eE]+)\s*$", re.M)


def _delivered(text: str, outer: list, ref_pins: list, branch_of) -> dict:
    """{pin: A} (a number or a series) the bench's top-level voltage
    sources deliver into each DUT pin whose outer node one of them drives.
    ngspice's branch current is the current into the source's + node, so a
    source delivers -branch out of its + node and +branch out of its -
    node. `branch_of(source)` is its branch current, or None."""
    by_node: dict = {}
    for line in emirlib._logical_lines(text):
        tok = line.split()
        if len(tok) < 3 or not tok[0].lower().startswith("v"):
            continue
        branch = branch_of(tok[0].lower())
        if branch is None:
            continue
        plus, minus = tok[1].lower(), tok[2].lower()
        by_node[plus] = by_node.get(plus, 0.0) - branch
        by_node[minus] = by_node.get(minus, 0.0) + branch
    return {pin: by_node[node.lower()]
            for pin, node in zip(ref_pins, outer)
            if node.lower() not in GROUND_NODES and node.lower() in by_node}


def supply_currents(text: str, outer: list, ref_pins: list, out: str) -> dict:
    """{pin: mA} the bench's top-level voltage sources deliver into each
    DUT pin whose outer node one of them drives (a pin on ground has
    none). ngspice's `<v>#branch` is the current into the source's +
    node, so a source delivers -branch out of its + node and +branch out
    of its - node. check_top_harden loads the tile's power feed to the
    macro with these (#700). `out` is ngspice's output: its `print all`
    lines `<v>#branch = ...`, which layoutlib's print parser skips."""
    op = {m.group(1).lower(): float(m.group(2))
          for m in BRANCH_RE.finditer(out)}
    return {pin: round(a * 1e3, 9) for pin, a in
            _delivered(text, outer, ref_pins, op.get).items()}


def supply_tran(text: str, outer: list, ref_pins: list, series: dict,
                weights) -> tuple[dict, dict]:
    """({pin: {mean, rms, peak}}, {mean, rms, peak}): supply_currents over
    a transient's window (mA, of |I|, trapezoid-weighted), and the same of
    the current the sources put into the block at each timepoint (the sum
    of every pin's positive delivery), which the block's ground carries
    out. `series` is _series_of's: a source's branch is `i(<source>)`."""
    import numpy as np

    pins = _delivered(text, outer, ref_pins,
                      lambda v: series.get(f"i({v})"))

    def stats(x):
        m, r, pk = emwhole.three(np.asarray(x, dtype=float) * 1e3, weights)
        return {"mean": round(m, 9), "rms": round(r, 9), "peak": round(pk, 9)}

    into = sum((np.maximum(np.asarray(a, dtype=float), 0.0)
                for a in pins.values()), np.zeros(len(weights)))
    return {pin: stats(a) for pin, a in pins.items()}, stats(into)


def simulate(work_dir, name, text, cname, timeout) -> str:
    bench = work_dir / name
    layoutlib.fresh(bench)
    bench.write_text(text, encoding="utf-8")
    try:
        return layoutlib.run_ngspice(bench, cwd=work_dir, timeout=timeout)
    except layoutlib.LayoutError as exc:
        if isinstance(exc.__cause__, subprocess.TimeoutExpired):
            raise CheckError(f"at corner {cname}: " + speclib.timeout_hint(
                "em_ir", timeout)) from exc
        raise CheckError(f"at corner {cname}: {exc}") from exc


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workspace", required=True, help="block workspace")
    ap.add_argument("--block", help="override state.json's 'block'")
    ap.add_argument("--timeout", type=float, default=None,
                    help="ngspice limit per corner, s (default: the spec's "
                    f"sim_timeout_s.em_ir, else {DEFAULT_TIMEOUT:g} s)")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)

    ws = Path(args.workspace).resolve()
    spec_path = ws / "spec" / "spec.yaml"
    if not spec_path.is_file() and (ws / "spec.yaml").is_file():
        spec_path = ws / "spec.yaml"
    spec = speclib.load_spec(spec_path) if spec_path.is_file() else None
    timeout = speclib.sim_timeout(spec, "em_ir", args.timeout, DEFAULT_TIMEOUT)
    block = layout_gen.block_of(ws, args.block)
    bench_tpl = find_bench(ws, block)
    limits = emirlib.load_limits()
    ir_v, ir_source = ir_limit_v(spec)

    import check_analog_lvs
    import check_pex_sim
    ref_path = check_analog_lvs.find_reference_netlist(ws, block)
    ref_text = ref_path.read_text(encoding="utf-8", errors="replace")
    ref_cell = check_analog_lvs.reference_cell(ws, block, ref_text)

    gds_path, topcell, _abs, _abstract = layout_gen.build(ws, block)
    rel_gds = str(gds_path.relative_to(ws))
    work_dir = ws / "log" / "em_ir"
    work_dir.mkdir(parents=True, exist_ok=True)
    raw, _log = layoutlib.run_magic_extract(
        work_dir, gds_path.resolve(), topcell, parasitics=True, geometry=True)
    raw_text = raw.read_text(encoding="utf-8", errors="replace")
    resistors = emirlib.subckt_resistors(raw_text, topcell)
    if not resistors:
        raise CheckError(f"{raw.name} has no wire resistor: magic split no "
                         "net, so no current density can be read off it")
    ref_pins = check_pex_sim.pins_of(ref_text, ref_cell)
    extracted = work_dir / f"{topcell}.pex.ordered.spice"
    layoutlib.fresh(extracted)
    sim_text, taps = emwhole.tap(
        check_pex_sim.reorder_pins(raw_text, topcell, ref_pins), topcell,
        resistors, limits)
    extracted.write_text(sim_text, encoding="utf-8")
    fh = emirlib.parse_fh((work_dir / f"{topcell}.fh").read_text(
        encoding="utf-8", errors="replace"))
    rnodes = emirlib.parse_rnodes((work_dir / f"{topcell}.res.ext").read_text(
        encoding="utf-8", errors="replace"))

    @functools.cache
    def tracer():
        return emwhole.Tracer(
            gds_path, topcell,
            *((work_dir / f"{topcell}.{x}").read_text(
                encoding="utf-8", errors="replace") for x in ("ext", "nodes")),
            limits)

    try:
        clusters = emirlib.cut_clusters(gds_path, topcell, limits,
                                        tracer().drawn_cuts())
    except emirlib.EmirError as exc:
        raise CheckError(str(exc)) from exc
    rails = rails_of(spec, ref_pins)
    try:
        insts = emirlib.resistor_instances(raw_text, topcell, limits)
        for sub in re.findall(r"^\s*\.subckt\s+(\S+)", raw_text, re.M | re.I):
            if sub.lower() != topcell.lower() and emirlib.resistor_instances(
                    raw_text, sub, limits):
                raise CheckError(
                    f"{raw.name} has PDK resistors inside subcell {sub}: "
                    "the gate reads body currents of the top cell's own "
                    "resistors only; flatten the extraction")
        ext_path = work_dir / f"{topcell}.ext"
        heads = emirlib.resistor_heads(
            gds_path, topcell, insts,
            emirlib.ext_resistors(ext_path.read_text(
                encoding="utf-8", errors="replace")) if insts else [],
            limits)
    except emirlib.EmirError as exc:
        raise CheckError(str(exc)) from exc
    probes = [r.probe(INST) for r in insts]
    _terms, mos_bulks = emirlib.device_terminals(raw_text, topcell)
    bulk = emirlib.body_nodes(emirlib.handed_on_nodes(insts, mos_bulks),
                              _terms, resistors, fh, rnodes)
    tran_tpl = find_tran_bench(ws, block)
    rate = cut_rater(tracer, rnodes, limits)

    if spec is None:
        sweep = [dict(check_pex_sim.BASE, name="tt")]
        nominal_vdd = None
    else:
        sweep, _scoped = sim_run.spec_sweep(ws)
        nominal_vdd = (spec.get("supply") or {}).get("vdd")
    template = bench_tpl.read_text(encoding="utf-8")
    pdk = layoutlib.pdk_root()
    rel_bench = str(bench_tpl.relative_to(ws))
    rel_tran = None if tran_tpl is None else str(tran_tpl.relative_to(ws))

    violations, by_corner = [], {}
    for corner in sweep:
        cname = corner["name"]
        tokens = check_pex_sim.corner_tokens(corner, nominal_vdd)
        text = with_op(template.format(
            pdk=pdk, extracted=extracted.resolve(), **tokens), probes)
        outer = check_dut(text, rel_bench, topcell, ref_cell, ref_pins)
        out = simulate(work_dir, f"{block}_emir_tb__{cname}.cir", text,
                       cname, timeout)
        op = layoutlib.parse_ngspice_prints(out)
        try:
            volts = emirlib.dut_voltages(op, INST, ref_pins, outer)
            v, facts = analyse(cname, volts, fh, rnodes, resistors, clusters,
                               limits, rails, ir_v, rel_gds, topcell, bulk,
                               rate)
            missing = [p for p in probes if p not in op]
            if missing:
                raise CheckError(f"at corner {cname}: ngspice printed no "
                                 f"body current for {missing[:4]}")
            rv, rfacts = check_resistors(
                cname, {r.name: op[r.probe(INST)] for r in insts}, insts,
                heads, limits, rel_gds, topcell)
            branch = {m[1].lower(): float(m[2])
                      for m in BRANCH_RE.finditer(out)}
            uv, facts["unsplit_nets"] = check_unsplit(
                cname, taps.currents(INST, branch.get), tracer, limits,
                rel_gds, topcell)
            dv, facts["drawn_wires"] = check_drawn_wires(
                cname, resistors, volts, rnodes, tracer, limits, rel_gds,
                topcell)
            violations += v + rv + uv + dv
            facts["resistors"] = rfacts
            facts["supply_ma"] = supply_currents(text, outer, ref_pins, out)
            if tran_tpl is not None:
                raw_name = f"{block}_emir_tran__{cname}.raw"
                ttext = with_tran(tran_tpl.read_text(encoding="utf-8").format(
                    pdk=pdk, extracted=extracted.resolve(), **tokens),
                    raw_name, probes)
                touter = check_dut(ttext, rel_tran, topcell, ref_cell,
                                   ref_pins)
                raw_path = work_dir / raw_name
                layoutlib.fresh(raw_path)
                simulate(work_dir, f"{block}_emir_tran_tb__{cname}.cir",
                         ttext, cname, timeout)
                if not raw_path.is_file():
                    raise CheckError(f"at corner {cname}: the transient "
                                     f"bench wrote no {raw_name}")
                series, t = _series_of(*emirlib.parse_raw(raw_path))
                tvolts = emirlib.dut_voltages(series, INST, ref_pins, touter)
                tv, tfacts = analyse_tran(cname, t, tvolts, fh, rnodes,
                                          resistors, clusters, limits,
                                          rel_gds, topcell, bulk, rate)
                missing = [p for p in probes if p not in series]
                if missing:
                    raise CheckError(f"at corner {cname}: the transient "
                                     f"saved no body current for "
                                     f"{missing[:4]}")
                trv, trf = check_resistors(
                    cname, {r.name: series[r.probe(INST)] for r in insts},
                    insts, heads, limits, rel_gds, topcell,
                    emirlib.trapezoid_weights(t))
                def branch_of(src, series=series):
                    return series.get(f"i({src})")

                tuv, tfacts["unsplit_nets"] = check_unsplit(
                    cname, taps.currents(INST, branch_of), tracer, limits,
                    rel_gds, topcell, emirlib.trapezoid_weights(t))
                tdv, tfacts["drawn_wires"] = check_drawn_wires(
                    cname, resistors, tvolts, rnodes, tracer, limits, rel_gds,
                    topcell, emirlib.trapezoid_weights(t))
                violations += tv + trv + tuv + tdv
                tfacts["resistors"] = trf
                tfacts["supply_ma"], tfacts["supply_return_ma"] = supply_tran(
                    ttext, touter, ref_pins, series,
                    emirlib.trapezoid_weights(t))
                facts["tran"] = tfacts
        except emirlib.EmirError as exc:
            raise CheckError(f"at corner {cname}: {exc}") from exc
        by_corner[cname] = facts

    worst_ir = {r: max(f["ir_mv"][r] for f in by_corner.values())
                for r in rails}
    supply_worst: dict = {}
    for cname, f in by_corner.items():
        for pin, ma in f["supply_ma"].items():
            if pin not in supply_worst or abs(ma) > abs(supply_worst[pin]["ma"]):
                supply_worst[pin] = {"ma": ma, "corner": cname}
    supply_tran_worst = None
    if tran_tpl is not None:
        supply_tran_worst = {"pins": {}, "return": {}}

        def widen(into, row):
            for k, v in row.items():
                into[k] = max(into.get(k, 0.0), v)

        for f in by_corner.values():
            for pin, row in f["tran"]["supply_ma"].items():
                widen(supply_tran_worst["pins"].setdefault(pin, {}), row)
            widen(supply_tran_worst["return"], f["tran"]["supply_return_ma"])
    payload = checklib.report(
        SCRIPT, ws / "layout", violations, topcell=topcell, gds=rel_gds,
        bench=rel_bench, extracted=str(extracted.relative_to(ws)),
        limits=str(emirlib.REFERENCE.relative_to(ENGINE.parent)),
        temperature_c=limits["temperature_c"], rails=rails,
        ir_checked=bool(rails),
        ir_bound_mv=round(ir_v * 1e3, 4), ir_bound_source=ir_source,
        ir_worst_mv=worst_ir, resistors=len(insts),
        resistors_unrated=sorted({r.model for r in insts
                                  if r.rule["body"] is None}),
        resistor_heads=len(heads), tran_bench=rel_tran,
        pulsed_checked=tran_tpl is not None,
        pulsed=limits["pulsed"] if tran_tpl is not None else None,
        supply_ma_worst=supply_worst, supply_tran_worst=supply_tran_worst,
        corners=list(by_corner), by_corner=by_corner)
    return payload, args.out


def main(argv=None) -> int:
    return checklib.cli_wrap(SCRIPT, lambda: run(argv), argv)


if __name__ == "__main__":
    raise SystemExit(main())
