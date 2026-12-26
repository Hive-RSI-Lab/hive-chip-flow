#!/usr/bin/env python
"""check_top_harden.py - msde's top_harden gate (docs/design.md "### M10.":
"the digital side hardens with the analog GDS as a LibreLane macro").

    check_top_harden.py --workspace MSDE_WS [--out FILE]

An msde block holds its two sides as nested workspaces, `digital/` (vde) and
`analog/` (ade). This gate assembles the chip top at `top/` and hardens it
with M4's own harden (check_harden.run, the same LibreLane job):

  top/spec/spec.yaml  the digital spec, minus tt_pins for every signal
                      interface.yaml names, plus a `macros:` entry binding
                      each of those signals to the analog cell's pin of the
                      same name, or a width-N signal to its N pins
                      <name>[N-1]..<name>[0] (engine/lib/ttlib.py's macros
                      schema), its files named relative to top/
  top/rtl/            a copy of digital/rtl
  top/harden/constraints.sdc
                      the top's design SDC (ttlib.prepare_harden_sdc), for
                      a spec with more than one clock domain: the
                      integrator's own <ws>/top.sdc when there is one, else
                      digital/harden/constraints.sdc with each crossing
                      signal's standalone pad bit moved onto the macro's pin
                      ([get_ports {ui_in[3]}] -> [get_pins
                      {u_analog/vco_out}]; top_sdc). top/ is rebuilt every
                      run, so a file written there by hand never survives
  top/harden/config.override.json
                      the top's harden config override (top_override): the
                      integrator's <ws>/top.override.json when there is one,
                      else a copy of digital/harden/config.override.json,
                      validated as check_harden validates the digital one
  top/macros/         the analog cell as LibreLane takes a macro: its GDS
                      (layout_gen, rebuilt from analog/layout/gen_<block>.py
                      like every ade layout gate does), a LEF abstract magic
                      writes from that GDS, a blackbox Verilog stub, and its
                      sized .subckt for LVS; and, when analog/spec/spec.yaml
                      declares macro_timing, its <cell>__<pvt>.lib from the
                      macro_lib gate. The SDC's clocks on the macro's pins are
                      then checked against the analog side's recorded ceiling
                      (macrolib.check_sdc) and a disagreement runs no harden

Analog pins that interface.yaml's `ua_pins: {<pin>: <k>}` names leave the
chip on the Tiny Tapeout analog pad ua[k]: the top becomes an analog tile
(`tiles`, from interface.yaml or the analog template's default), hardened
on the vendored analog pin template, and LibreLane routes each such pin
to its pad (engine/lib/ttlib.py, "Analog tile").
Analog pins that interface.yaml names nowhere are its supplies; the one
named like vdd goes to VPWR and the one like vss to VGND (PDN macro hookup).
The macro sits in the middle of the tile. Where it and its PDN halo then
leave no full-width std-cell row below or above it, it moves in y to the
nearest place on the row grid that leaves one (row_location); where no y
does, that is a `macro_leaves_no_row` finding (no harden runs). It is then
slid along x by whole sites (no
further than one stripe pitch) to where the tile's Metal4 stripes reach
both its supplies past the cell's own Metal4 (power_location); where none
does, that is a `macro_power_unreachable` finding (no harden runs). With no
PR boundary, or with one that covers only part of it, the macro's GDS
gets one over what it draws (clean_gds): LibreLane's Magic.StreamOut needs
one, and magic places the macro by its lower-left.
The recipe - LEF by magic's `lef write`, the PDN's Metal3-Metal4
connect, extraction from GDS - is
docs/spikes/macro_harden.md's, except in two ways. The LEF abstract covers
everything the macro draws, never a PR boundary smaller than that (one a
flattened standard cell left behind); magic writing an abstract more than
1 um short of the drawn extent on either axis is a refusal. And the LEF is
written -pinonly: each port's pin is the rectangle of metal under its label
(a supply's adds its net's Metal3) and the rest of the macro is OBS, so the
router never lands on a port's internal wiring. A port label on no metal of
its own layer, or a port the LEF gives no pin 0.23 um a side, is a refusal;
a label that names no port is dropped, its metal OBS. The macro's GDS
is moved so what it draws starts at (0, 0), and a LEF ORIGIN other than
0 0 is a refusal: the final GDS puts the cell's origin where OpenROAD put
the abstract's lower-left, so the two must coincide. Before the LEF is
written the macro gets the PDK's dummy-COMP fill (fill_macro, the rules of
the PDK's fill_comp.rb), since the top's fill skips a macro and DCF.1a
judges the macro's inside at top_drc and the precheck. The tile's
Metal4 stripes join the macro on Metal3 only, so a supply pin with no
Metal3 shape is a `macro_power_unreachable` finding (no harden runs); a
supply's Metal3 the cell's own Metal4/Metal5 wholly covers (a via pad under
its strap) is not offered as a pin, since the PDN refuses a buried pin.
After the harden, each tile power port the macro cuts short (a Metal4
stripe stopped at its halo, not running within 10 um of both the tile's
bottom and top edges, which the precheck's pin check fails) moves from the
tile LEF's pins to its OBS (trim_power_pins; `power_ports_to_obs` lists
them); the metal stays, tied to the full stripes by the cell rails.

Refuses (exit 2) when either nested workspace or a piece the assembly needs
is missing. An analog macro larger than the tile - by its LEF SIZE or by
what its GDS draws, whichever is larger - is a `macro_too_large` finding
(no harden runs); so is a `ua_pins` map off the analog template - an
index used twice, a gap below the highest pad, more pads than the tile has
(`ua_pin_off_template`, no harden runs). LibreLane failures are
check_harden's findings, passed on, its `qor_diff` included: the top is
compared with the recorded top_harden (reports/recorded/gate-top_harden.json
of this workspace, #340), never with the digital side's harden, and a
regression is the same `qor_regression` warning (an error under the digital
spec's harden_signoff.qor_regressions). The digital spec's
harden_signoff.power_budget_mw holds the top's digital power too
(`power_over_budget`). The analog macro's power is not in it: the liberties
macrolib writes model none, so add the em_ir bench's supply current by hand. A finished harden also fails on a max
slew or max cap violation at any corner of the signoff STA
(`max_slew_violation`, `max_cap_violation`, naming the pins; gates.yaml's
top_harden_metrics, check_harden.corner_drv_metrics), so a macro liberty's
max_transition and max_capacitance hold; the report's `drv_metrics` is the
per-corner table. Pins on the ua[k] pad nets are listed there as
`analog_pad` and not counted: STA sees no digital driver or receiver on an
analog pad, only LibreLane's default input drive and output load for every
port, which no analog tile meets at ss.

The tile's power feed to each macro is judged too (#700). Before the
harden, the analog side's fresh em_ir record (a pass, or a fail on its own
limits) gives the current each supply pin draws at its worst corner; with
none, its bench runs here, and a bench that does not run or drives no
current into the macro's vdd pin is a refusal. After it, that current is
loaded on the macro's pin shapes in the final ODB's VPWR and VGND grids and
solved as resistors from the full-height Metal4 ports (feedlib, OpenROAD's
PSM netlist). A wire or via over its em_limits.yaml limit, or the drop at
the macro plus the flow's ir__drop__worst over the IR budget (gates.yaml,
or harden_signoff.ir_budget_pct), is `macro_feed_over`; the report's
`power_feed` holds each net's current, drop and worst wire and via.

A macro's non-clock outputs are never buffered (#191): repair_design would
buffer such a net over and over until the job runs out of memory. Before
the harden, a synthesis probe (check_harden.run --to Yosys.Synthesis, run
tag `probe`) reads the net on each such pin from the synthesized netlist,
whatever alias synthesis kept, and the spec's `dont_touch_nets` ({pin:
net}) names them exactly for RSZ_DONT_TOUCH_RX (ttlib.dont_touch_rx). A pin
with no single net there is `macro_net_unresolved` (no harden runs). After
it, the harden's own synthesis must put the same net on the pin
(`macro_net_unresolved`) and each placement and repair step's log must
report the net don't-touch (`macro_net_not_dont_touch`), even when the flow
failed; the report's `dont_touch_nets` lists them by <instance>/<pin>.

A macro's clock output stays repairable, since CTS has to buffer it, so it is
proven instead (#191). The same probe reads the net on each clock pin
(`macro_clock_net_unresolved` when it has no single net, and no harden runs).
After the harden, the deepest netlist the run reached is walked from the pin
by name: the pin must still be on that net, the CTS log must name the net as
a clock's (`macro_clock_net_unresolved`), every buffer on the way must be one
CTS named for that net or clock, and the leaf pins must be the ones synthesis
put on the net (`macro_clock_buffer_unproven`). The report's `clock_proof`
lists each by <instance>/<pin>.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ENGINE = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))
import checklib  # noqa: E402
import emirlib  # noqa: E402
import feedlib  # noqa: E402
import layoutlib  # noqa: E402
import macrolib  # noqa: E402
import netlistlib  # noqa: E402
import speclib  # noqa: E402
import statelib  # noqa: E402
import ttlib  # noqa: E402
import yaml  # noqa: E402
import yamlio  # noqa: E402
from checklib import CheckError  # noqa: E402

SCRIPT = "check_top_harden"
TOP_DIR = "top"
# the integrator's SDC for the assembled top, beside interface.yaml
TOP_SDC_NAME = "top.sdc"
# the integrator's harden config override for the assembled top, beside
# top.sdc (top_override)
TOP_OVERRIDE_NAME = "top.override.json"
INSTANCE = ttlib.ANALOG_MACRO_INSTANCE
VDD_RE = re.compile(r"^(a?vdd|vpwr|vcc)", re.IGNORECASE)
VSS_RE = re.compile(r"^(a?vss|gnd|vgnd)", re.IGNORECASE)
# the layer engine/lib/macro_pdn.tcl joins to the tile's Metal4 stripes,
# and the stripes' own layer
MACRO_POWER_LAYER = "Metal3"
NEXT_UP = "Metal4"
# Metal4's wide-metal spacing (Mn.2b), what the PDN keeps a stripe from OBS
STRIPE_SPACING_UM = 0.3


def _yaml(path: Path, what: str) -> dict:
    if not path.is_file():
        raise CheckError(f"no {what} at {path}")
    data = yamlio.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise CheckError(f"{path}: not a YAML mapping")
    return data


def nested(ws: Path, side: str, skill: str) -> Path:
    sub = ws / side
    data = checklib.load_json(sub / "state.json", f"{side}/state.json")
    if data.get("skill") != skill:
        raise CheckError(f"{side}/ is skill {data.get('skill')!r}, "
                         f"expected {skill!r}")
    return sub


def clean_gds(src: Path, dst: Path, cell: str) -> None:
    """Re-write src without klayout's context-info cell, with `cell` moved
    so what it draws starts at (0, 0). klayout hides the context cell, but
    magic reads it as a real one, so the hardened GDS comes out with two
    top cells and LibreLane's KLayout.Render step fails
    (docs/spikes/macro_harden.md). A cell drawn below or left of its origin
    makes magic write a LEF ORIGIN: OpenROAD routes to the abstract's
    lower-left at the DEF point but the final GDS puts the cell's origin
    there, so every pin lands off its route (ece298a's R-2R DAC, a Metal3
    vss strap below y=0, 12 LVS errors). A cell with no PR boundary gets
    one over what it draws: LibreLane's Magic.StreamOut reads the macro's
    size from it and stops without one ("Failed to extract PR boundary"),
    and write_lef's abstract ignores it either way. A PR boundary that is not
    the whole drawn extent is replaced by one that is: magic places the
    macro by its boundary's lower-left at the DEF point while OpenROAD and
    the LEF use the drawn extent, so a smaller one (the R-2R DAC's 8 rows of
    std cells, each with its own PR_bndry) shifts the whole macro in
    magic's view, and the top LEF magic writes has shapes outside its SIZE
    (tt-support-tools' precheck LEF check)."""
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(src))
    top = layout.cell(cell)
    if top is None:
        raise CheckError(f"{src.name} has no cell {cell!r}")
    box = top.bbox()
    if not box.empty() and (box.left or box.bottom):
        top.transform(db.Trans(-box.left, -box.bottom))
    pr = layout.find_layer(*PR_BOUNDARY)
    whole = db.Box() if box.empty() else db.Box(0, 0, box.width(), box.height())
    if not box.empty() and (pr is None or db.Region(top.shapes(pr)).bbox() != whole):
        pr = layout.layer(*PR_BOUNDARY) if pr is None else pr
        top.shapes(pr).clear()
        top.shapes(pr).insert(whole)
    opts = db.SaveLayoutOptions()
    opts.write_context_info = False
    layout.write(str(dst), opts)


# gf180mcu's PR_bndry (GDS layer, datatype)
PR_BOUNDARY = (0, 0)


# Dummy-COMP fill, as the PDK's own libs.tech/klayout/tech/scripts/
# fill_comp.rb draws it: 5 um squares on COMP_Dummy, 3 um apart (DCF.2a),
# each row stepped 1.6 um (DCF.3), kept off every layer that script keeps
# it off, by the same distance (um).
COMP_DUMMY = (22, 4)
FILL_SQUARE = 5.0
FILL_SPACE = 3.0
FILL_SKEW = 1.6
FILL_KEEPOUT = {          # (layer, datatype): space, the rule that sets it
    (22, 0): 3.5,         # COMP, DCF.4
    (22, 4): FILL_SPACE,  # COMP_Dummy already there, DCF.2a
    (30, 0): 1.5,         # Poly2, DCF.5
    (110, 5): 3.5,        # RES_MK, DCF.8a
    (37, 0): 7.0,         # Pad, DCF.9
    (111, 5): 3.5,        # NDMY, DCF.11a
    (151, 5): 3.0,        # IND_MK, DCF.12
}
FILL_RING = {             # well edges, filled neither side (DCF.6abcd)
    (21, 0): 1.3,         # Nwell
    (12, 0): 4.0,         # DNWELL
    (204, 0): 1.3,        # LVPWELL
    (55, 0): 1.3,         # Dualgate
}
# fill_comp.rb keeps 26 um off a die's edge for the scribe line (DCF.7a); a
# macro's edge is inside the die, so the fill runs right up to it. Nothing
# the top draws comes near: LibreLane keeps its 10 um macro halo free of
# standard cells, past DCF.4's 3.5 um and every well space above, and that
# halo is bare COMP, so a strip the fill left bare inside the macro's edge
# would add to it towards DCF.1a's 20 um.


def fill_macro(gds: Path, cell: str) -> int:
    """Draw dummy COMP into `cell` of gds, in place, and return how many
    squares went in. The top's fill treats the macro as a blockage, and the
    block's own DRC leaves the dummy decks off (layoutlib.DRC_SKIPPED), so
    without this nothing fills it and top_drc and the precheck each fail
    DCF.1a on any 20 um of the macro with no COMP (ece298a's R-2R DAC,
    breakage 37). COMP_Dummy is the only fill the decks demand - the dummy
    poly and metal decks only space fill that exists, and density is off.
    It lies under every metal, and magic reads it as filldiff, which makes
    no device and connects to nothing, so LVS and the LEF's pins and OBS
    are as they were. The squares go in as plain shapes, inside the
    drawn extent, so the extent the LEF and macro_size read is unchanged."""
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(gds))
    top = layout.cell(cell)
    if top is None:
        raise CheckError(f"{gds.name} has no cell {cell!r}")
    if top.bbox().empty():
        return 0
    um = 1 / layout.dbu

    def shapes(spec) -> "db.Region":
        idx = layout.find_layer(*spec)
        if idx is None:
            return db.Region()
        return db.Region(top.begin_shapes_rec(idx)).merged()

    frame = db.Region(top.bbox())
    keep_out = db.Region()
    for spec, space in FILL_KEEPOUT.items():
        keep_out += shapes(spec).sized(round(space * um))
    for spec, space in FILL_RING.items():
        well = shapes(spec)
        keep_out += (well.sized(round(space * um))
                     - well.sized(round(-space * um)))
    region = frame - keep_out
    if region.is_empty():
        return 0

    scratch = layout.create_cell(f"{cell}__fill")
    square = layout.create_cell(f"{cell}__fill_square")
    box = db.Box(0, 0, round(FILL_SQUARE * um), round(FILL_SQUARE * um))
    dummy = layout.layer(*COMP_DUMMY)
    square.shapes(dummy).insert(box)
    pitch = round((FILL_SQUARE + FILL_SPACE) * um)
    skew = round(FILL_SKEW * um)
    scratch.fill_region(region, square.cell_index(), box,
                        db.Vector(pitch, skew), db.Vector(skew, pitch),
                        db.Point(), None, db.Vector(), None)
    # the fixed grid misses a strip narrower than its pitch (pll_analog's
    # 9 um strip beside its VCO well, DCF.1a at the tile): what it left,
    # kept FILL_SPACE off the squares placed, is filled again on a square
    # grid from an origin klayout picks for each part
    space = round(FILL_SPACE * um)
    for _ in range(3):
        placed = db.Region(scratch.begin_shapes_rec(dummy)).merged()
        rest = region - placed.sized(space)
        scratch.fill_region(rest, square.cell_index(), box,
                            db.Vector(pitch, 0), db.Vector(0, pitch),
                            None, None, db.Vector(), None)
        if (db.Region(scratch.begin_shapes_rec(dummy)).merged().count()
                == placed.count()):
            break
    scratch.flatten(True)
    # a skewed fill_region can place one square more than once; merged,
    # each is drawn once (none touch another: they are 3 um apart)
    fill = db.Region(scratch.shapes(dummy)).merged()
    top.shapes(dummy).insert(fill)
    for tmp in (scratch, layout.cell(f"{cell}__fill_square")):
        if tmp is not None:
            layout.delete_cell(tmp.cell_index())
    opts = db.SaveLayoutOptions()
    opts.write_context_info = False
    layout.write(str(gds), opts)
    return fill.count()


def signal_pins(signals: dict[str, str],
                widths: dict[str, int]) -> dict[str, str]:
    """{analog .subckt pin: signal} - a width-N interface signal is the N
    pins `<name>[N-1]`..`<name>[0]`, the names a bus bit takes in a SPICE
    netlist, a GDS label and the LEF magic writes; width 1 is the bare name."""
    out: dict[str, str] = {}
    for sig in signals:
        w = int(widths.get(sig, 1))
        for pin in ([f"{sig}[{i}]" for i in range(w)] if w > 1 else [sig]):
            out[pin] = sig
    return out


def tcl_tok(name: str) -> str:
    """Brace a magic Tcl token. Magic reads its script as Tcl, so an unbraced
    bus-bit pin name like dac_code[0] runs [0] as a nested command and the
    port command silently sees a bare, mangled name - braces make it a
    literal token instead (engine/scripts/check_drc.py:91 escapes brackets
    the same way, for the same reason)."""
    return "{" + name + "}"


def port_lines(sig_pins: dict[str, str], signals: dict[str, str],
              ua: dict[str, int]) -> list[str]:
    """The `port ... use ...` / `port ... class ...` magic Tcl lines for
    every interface signal pin (a2d pins are macro outputs, d2a are inputs)
    and every ua pad pin (inout), each pin name braced per tcl_tok."""
    lines = []
    for pin, sig in sorted(sig_pins.items()):
        cls = "output" if signals[sig] == "a2d" else "input"
        lines += [f"port {tcl_tok(pin)} use signal",
                 f"port {tcl_tok(pin)} class {cls}"]
    for pin in sorted(ua):
        lines += [f"port {tcl_tok(pin)} use signal",
                 f"port {tcl_tok(pin)} class inout"]
    return lines


def analog_macro(analog: Path, signals: dict[str, str], out_dir: Path,
                 ua: dict[str, int] | None = None,
                 widths: dict[str, int] | None = None) -> dict:
    """Write the analog cell's GDS, LEF, stub and .subckt under out_dir;
    return its ttlib `macros` entry (without location). `ua` maps analog
    pins to the ua pads they go out on."""
    ua = ua or {}
    widths = widths or {}
    sig_pins = signal_pins(signals, widths)
    import check_analog_lvs
    import layout_gen
    import sim_run

    block = layout_gen.block_of(analog, None)
    gds, cell, _abs_path, _abstract = layout_gen.build(analog, block)
    ref_path = check_analog_lvs.find_reference_netlist(analog, block)
    ref_text = ref_path.read_text(encoding="utf-8", errors="replace")
    ref_cell = check_analog_lvs.reference_cell(analog, block, ref_text)
    if ref_cell.lower() != cell.lower():
        raise CheckError(f"the analog layout's top cell {cell!r} is not the "
                         f"schematic's .subckt {ref_cell!r}")
    sizing = sim_run.load_sizing(analog)
    if sizing:
        ref_text, _applied = check_analog_lvs.sized_reference(
            ref_text, ref_cell, sizing)
    pins = [p for p in netlistlib.subckt_pins(ref_text)[ref_cell.lower()]
            if "=" not in p]  # drop .subckt parameter defaults

    missing = sorted((set(sig_pins) | set(ua)) - {p.lower() for p in pins})
    if missing:
        raise CheckError(f"interface.yaml names {missing}, which the analog "
                         f".subckt {ref_cell} ({pins}) does not have")
    both = sorted(set(signals) & set(ua))
    if both:
        raise CheckError(f"interface.yaml names {both} both as a signal and "
                         "in ua_pins; a pin crosses to the digital side or "
                         "goes out on a pad, not both")
    supplies = [p for p in pins
                if p.lower() not in sig_pins and p.lower() not in ua]
    vdd = [p for p in supplies if VDD_RE.match(p)]
    vss = [p for p in supplies if VSS_RE.match(p)]
    if len(vdd) != 1 or len(vss) != 1 or len(supplies) != 2:
        raise CheckError(f"the analog cell's non-interface pins {supplies} "
                         "must be exactly one supply (vdd...) and one ground "
                         "(vss/gnd...)")
    vdd, vss = vdd[0], vss[0]

    out_dir.mkdir(parents=True, exist_ok=True)
    gds_out = out_dir / f"{cell}.gds"
    clean_gds(gds, gds_out, cell)
    fill_macro(gds_out, cell)
    spice_out = out_dir / f"{cell}.spice"
    spice_out.write_text(ref_text, encoding="utf-8")

    lef_out = write_lef(gds_out, cell, [
        *port_lines(sig_pins, signals, ua),
        f"port {tcl_tok(vdd)} use power", f"port {tcl_tok(vdd)} class inout",
        f"port {tcl_tok(vss)} use ground", f"port {tcl_tok(vss)} class inout"],
        {**{p: False for p in [*sig_pins, *ua]}, vdd: True, vss: True})

    def rng(s: str) -> str:
        w = int(widths.get(s, 1))
        return f"[{w - 1}:0] " if w > 1 else ""
    sig_decls = [f"    {'output' if d == 'a2d' else 'input '} wire {rng(s)}{s}"
                 for s, d in sorted(signals.items())]
    sig_decls += [f"    inout  wire {pin}" for pin in sorted(ua)]
    stub = out_dir / f"{cell}.v"
    stub.write_text("\n".join([
        f"// {cell}.v - generated by check_top_harden.py: the blackbox the",
        "// synthesiser sees for the analog macro. Power pins exist only",
        "// under USE_POWER_PINS (PDN_MACRO_CONNECTIONS ties them).",
        "(* blackbox *)",
        f"module {cell} (",
        "`ifdef USE_POWER_PINS",
        f"    inout  wire {vdd},", f"    inout  wire {vss},",
        "`endif",
        ",\n".join(sig_decls),
        ");", "endmodule", ""]), encoding="utf-8")

    return {"cell": cell, "instance": INSTANCE, "orientation": "N",
            "power": {"vdd": vdd, "vss": vss},
            "pins": {s: s for s in sorted(signals)},
            **({"ua": dict(sorted(ua.items()))} if ua else {}),
            "files": {"gds": str(gds_out.resolve()),
                      "lef": str(lef_out.resolve()),
                      "vh": str(stub.resolve()),
                      "spice": str(spice_out.resolve())}}


# gf180mcuD's routing stack in GDS layer numbers: each metal (its labels on
# datatype 10, some generators' on the drawing datatype 0) and the via up
# from it.
METALS = {"Metal1": 34, "Metal2": 36, "Metal3": 42, "Metal4": 46,
          "Metal5": 81}
VIAS_UP = {"Metal1": 35, "Metal2": 38, "Metal3": 40, "Metal4": 41}
LABEL_DATATYPE = 10
# gf180mcu's FuseTop, a MIM cap's top plate: it sits between Metal4 (the
# bottom plate) and Metal5, and the Via4 on it joins the top plate to
# Metal5, never the Metal4 under it
MIM_TOP = (75, 0)
# gf180's narrowest metal (Metal1, 0.23 um): a pin narrower than this is
# magic's 10 nm label point, not metal a router can land on.
MIN_PIN_UM = 0.23


def pin_lines(gds: Path, cell: str, ports: dict[str, bool]) -> list[str]:
    """The magic Tcl lines, run after `port makeall`, that make `lef write
    -pinonly` give each port in `ports` ({name: is a supply}) a pin a router
    can land on and offer nothing else. -pinonly writes a port's label as
    its pin and the rest of its net as OBS, and the generators' labels are
    GDS points, so each port's label is grown to the rectangle of its own
    layer's metal under it. A label `ports` does not name is deleted, so its
    net goes out as OBS. A supply also gets a port label on each Metal3
    rectangle of its net, where macro_pdn.tcl joins the tile's stripes -
    except one the cell's own higher metal wholly covers (buried), since
    -pinonly writes that metal as OBS and OpenROAD's PDN stops the harden
    on a pin its OBS covers (PDN-0006, even a via pad under the supply's
    own Metal4). Refuses a port label that sits on no metal of its layer."""
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(gds))
    top = layout.cell(cell)

    def region(layer: int, datatype: int = 0):
        li = layout.find_layer(layer, datatype)
        return (db.Region() if li is None else
                db.Region(top.begin_shapes_rec(li)).merged())

    def rects(reg) -> list:
        return [t.bbox() for poly in reg.each()
                for t in poly.decompose_trapezoids(db.Polygon.TD_simple)
                if t.is_box()]

    def um(b) -> str:
        return " ".join(f"{v * layout.dbu:.3f}um"
                        for v in (b.left, b.bottom, b.right, b.top))

    metal = {m: region(n) for m, n in METALS.items()}
    via_up = {m: region(n) for m, n in VIAS_UP.items()}
    # a Via4 on a MIM's top plate is no Metal4-Metal5 via: counted as one
    # it joins the cap's two nets (the PLL's vss took vctrl's Metal3)
    via_up["Metal4"] -= via_up["Metal4"].interacting(region(*MIM_TOP))
    names = list(METALS)

    def net_metal3(layer: str, start) -> list:
        net = {m: start if m == layer else db.Region() for m in names}
        while True:
            grown = dict(net)
            for lo, hi in zip(names, names[1:]):
                grown[hi] = grown[hi] + metal[hi].interacting(
                    via_up[lo].interacting(net[lo]))
                grown[lo] = grown[lo] + metal[lo].interacting(
                    via_up[lo].interacting(net[hi]))
            grown = {m: r.merged() for m, r in grown.items()}
            if all(grown[m].count() == net[m].count() for m in names):
                return rects(net["Metal3"])
            net = grown

    above = names[names.index(MACRO_POWER_LAYER) + 1:]

    def buried(box) -> bool:
        # OpenROAD's InstanceGrid::checkSetup sums a pin box's overlap with
        # every OBS rectangle above its layer and stops at >= its area;
        # magic's OBS tiles a layer without overlap, so the sum is per layer
        r = db.Region(box)
        return sum((r & metal[m]).area() for m in above) >= box.area()

    wanted = {p.lower(): p for p in ports}
    lines, supply_rects = [], {}
    for layer, gds_layer in METALS.items():
        # a generator may label a metal on its drawing datatype as well as
        # the label one; magic reads both as labels and -pinonly would
        # write each one as a pin, so both are read (once per point)
        texts = {}
        for datatype in (LABEL_DATATYPE, 0):
            li = layout.find_layer(gds_layer, datatype)
            for s in [] if li is None else top.shapes(li).each():
                if s.is_text():
                    texts.setdefault(
                        (s.text.string, s.text.x, s.text.y), s.text)
        for text in texts.values():
            at = db.Box(text.x - 5, text.y - 5, text.x + 5, text.y + 5)
            lines += ["select clear", f"box {um(at)}", "select area labels"]
            pin = wanted.get(text.string.lower())
            if pin is None:
                lines.append("delete")
                continue
            shape = metal[layer].interacting(db.Region(at))
            under = [r for r in rects(shape)
                     if r.contains(db.Point(text.x, text.y))]
            if not under:
                x, y = text.x * layout.dbu, text.y * layout.dbu
                raise CheckError(
                    f"{gds.name}: the label {pin} at ({x:.3f}, {y:.3f}) "
                    f"sits on no {layer}, so its "
                    f"pin would be a 10 nm point; put it on the {layer} the "
                    "pin is")
            pin_box = max(under, key=lambda r: r.area())
            lines.append(f"setlabel box {um(pin_box)}")
            if ports[pin]:
                supply_rects.setdefault(pin, set()).update(
                    r for r in net_metal3(layer, shape)
                    if r != pin_box and not buried(r))
    for pin, boxes in sorted(supply_rects.items()):
        for box in sorted(boxes, key=lambda b: (b.left, b.bottom)):
            lines += ["select clear", f"box {um(box)}",
                      f"label {tcl_tok(pin)} c metal3",
                      f"port make [port {tcl_tok(pin)} index]"]
    return lines + ["select clear"]


def lef_pins_too_small(lef: Path, pins: list[str]) -> list[str]:
    """The pins in `pins` the LEF gives no rectangle at least MIN_PIN_UM
    on each side - none at all, or only magic's 10 nm label point."""
    text = lef.read_text(encoding="utf-8", errors="replace")
    bad = []
    for pin in pins:
        m = re.search(rf"^\s*PIN\s+{re.escape(pin)}\s*$(.*?)^\s*END\s+"
                      rf"{re.escape(pin)}\s*$", text,
                      re.MULTILINE | re.DOTALL | re.IGNORECASE)
        sides = [(float(x1) - float(x0), float(y1) - float(y0))
                 for x0, y0, x1, y1 in re.findall(
                     r"RECT\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s*;",
                     m.group(1) if m else "")]
        if not any(min(s) >= MIN_PIN_UM - 1e-6 for s in sides):
            bad.append(pin)
    return bad


def write_lef(gds_out: Path, cell: str, ports: list[str],
              pins: dict[str, bool]) -> Path:
    """magic's LEF abstract of `cell` in gds_out, written beside it;
    ports are the magic lines that set each pin's use and class, pins
    {name: is a supply} the cell's ports. Each pin is the metal under its
    label (pin_lines) and everything else the cell draws is OBS, so a
    router lands only where a port's label says. The abstract covers what
    the cell draws: refuses when it comes out more than 1 um short of that,
    or when a pin comes out with no rectangle a router can land on. The
    cell must draw from (0, 0) (clean_gds): a LEF ORIGIN other than 0 0 is
    refused, since the final GDS places the cell's origin, not the
    abstract's lower-left, where OpenROAD routed to it."""
    lef_out = gds_out.with_suffix(".lef")
    layoutlib.fresh(lef_out)
    script = "\n".join([
        "drc off", "crashbackups disable", "locking disable",
        f"gds read {gds_out.name}", f"load {cell}", "select top cell",
        # gds read turns the PR-boundary layer into FIXED_BBOX, and lef
        # write takes that as SIZE. A layout that flattens standard cells
        # carries only their boundaries, so the abstract shrank to those
        # cells and LibreLane placed the rest of the drawn macro over the
        # tile's standard-cell rows (PDN-0179, "Unable to repair all
        # channels"). Cleared, the abstract is everything magic reads.
        "property FIXED_BBOX {}",
        "port makeall", *pin_lines(gds_out, cell, pins), *ports,
        # plain `lef write` made each port's whole net its pin, so the
        # router dropped vias onto internal metal beside geometry the OBS
        # never named (ece298a's R-2R DAC, 23 DRC and 73 LVS findings)
        "property LEFclass BLOCK", f"lef write {lef_out.name} -pinonly",
        "quit -noprompt", ""])
    proc = layoutlib.run_eda(["magic", "-noconsole", "-dnull"],
                             cwd=gds_out.parent, timeout=300,
                             stdin_text=script)
    layoutlib.require_ok(proc, "magic lef write")
    if not lef_out.is_file():
        raise CheckError(f"magic wrote no {lef_out.name}: "
                         f"{(proc.stdout or '')[-1500:]}")
    size, drawn = lef_size(lef_out), gds_extent(gds_out, cell)
    if any(a < b - 1.0 for a, b in zip(size, drawn)):
        raise CheckError(f"magic's abstract {lef_out.name} (SIZE {size}) is "
                         f"smaller than what {gds_out.name} draws ({drawn}); "
                         "LibreLane would place the macro's geometry off its "
                         "abstract")
    origin = lef_origin(lef_out)
    if any(abs(v) > 0.0005 for v in origin):
        raise CheckError(f"magic's abstract {lef_out.name} has ORIGIN "
                         f"{origin[0]:.3f} {origin[1]:.3f}, so the routes "
                         f"OpenROAD draws to its pins would miss {cell}'s "
                         "pins in the final GDS; move what the cell draws "
                         "to start at (0, 0) (clean_gds does this for the "
                         "assembled top)")
    small = lef_pins_too_small(lef_out, list(pins))
    if small:
        raise CheckError(f"magic's abstract {lef_out.name} gives {small} no "
                         f"pin at least {MIN_PIN_UM} um on each side; label "
                         "each port on the metal the router should reach")
    return lef_out


def lef_pin_layers(lef: Path, pin: str) -> set[str]:
    """The layers a LEF pin's PORT shapes are on."""
    text = lef.read_text(encoding="utf-8", errors="replace")
    m = re.search(rf"^\s*PIN\s+{re.escape(pin)}\s*$(.*?)^\s*END\s+"
                  rf"{re.escape(pin)}\s*$", text, re.MULTILINE | re.DOTALL)
    return set(re.findall(r"^\s*LAYER\s+(\S+)\s*;", m.group(1),
                          re.MULTILINE)) if m else set()


def lef_rects(lef: Path, layer: str,
              pin: str | None = None) -> list[tuple[float, ...]]:
    """The RECTs on `layer` of the LEF pin `pin`, or with pin None every
    RECT on `layer` in the macro - its pins' and its OBS."""
    text = lef.read_text(encoding="utf-8", errors="replace")
    out, section, on = [], None, None
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        if words[0] == "PIN" and len(words) > 1:
            section = words[1]
        elif words[0] == "OBS":
            section = None
        elif words[0] == "LAYER" and len(words) > 1:
            on = words[1]
        elif words[0] == "RECT" and on == layer and (
                pin is None or section == pin):
            out.append(tuple(float(v) for v in words[1:5]))
    return out


def supply_reach(lef: Path, pin: str, half: float,
                 halo: float = ttlib.MACRO_PDN_HALO_UM,
                 space: float = STRIPE_SPACING_UM
                 ) -> list[tuple[float, float]]:
    """The x intervals (in the cell's own frame) where the centre of one of
    the tile's vertical Metal4 stripes, `half` um each side of it, crosses
    one of `pin`'s Metal3 rectangles with no Metal4 of the cell within
    `halo` + `space` of the stripe between that rectangle and the cell's
    top or bottom edge. The PDN cuts a stripe at each of the macro's OBS
    grown by the PDN halo and the layer's spacing (OpenROAD's
    InstanceGrid::getInstanceObstructions), so only there does the stripe
    reach the pin from the tile's grid and get its Metal3-Metal4 vias
    (PDN-0232: a macro grid with no vias). Every Metal4 of the cell counts,
    its own nets too: -pinonly writes them as OBS."""
    metal4 = lef_rects(lef, NEXT_UP)
    grow = halo + space
    reach: list[tuple[float, float]] = []
    for x0, y0, x1, y1 in lef_rects(lef, MACRO_POWER_LAYER, pin):
        for below in (True, False):
            free = [(x0 + half, x1 - half)]
            for bx0, by0, bx1, by1 in metal4:
                if (by0 - grow < y1) if below else (by1 + grow > y0):
                    lo, hi = bx0 - half - grow, bx1 + half + grow
                    free = [part for a, b in free for part in
                            ((a, min(b, lo)), (max(a, hi), b))
                            if part[0] <= part[1]]
            reach += free
    return sorted({(round(a, 3), round(b, 3)) for a, b in reach})


def power_location(macro: dict, die_area: str, start: list[float],
                   stripes: list[tuple[str, float]], half: float,
                   pitch: float) -> list[float] | None:
    """The macro's lower-left nearest `start` along x, on the site grid and
    no further than one stripe `pitch`, where a stripe of VPWR reaches its
    vdd pin and one of VGND its vss pin (supply_reach); None when no such
    place keeps it in the die."""
    lef = Path(macro["files"]["lef"])
    w = macro_size(lef, Path(macro["files"]["gds"]), macro["cell"])[0]
    reach = {net: supply_reach(lef, macro["power"][side], half)
             for net, side in (("VPWR", "vdd"), ("VGND", "vss"))}
    _x0, _y0, dx, _dy = (float(v) for v in die_area.split())
    steps = int(pitch / ttlib.SITE_WIDTH_UM) + 1
    for n in sorted(range(-steps, steps + 1), key=lambda k: (abs(k), k)):
        x = round(start[0] + n * ttlib.SITE_WIDTH_UM, 2)
        if x < 0 or x + w > dx:
            continue
        if all(any(a <= c - x <= b for net_c, c in stripes if net_c == net
                   for a, b in spans) for net, spans in reach.items()):
            return [x, start[1]]
    return None


def unpowered_supplies(macro: dict) -> list[str]:
    """The macro's supply pins with no Metal3 shape. macro_pdn.tcl connects
    the tile's Metal4 stripes to the macro on Metal3 and nowhere else, so
    such a pin can never join the grid (PDN-0232, then PDN-0233)."""
    lef = Path(macro["files"]["lef"])
    return [pin for pin in (macro["power"]["vdd"], macro["power"]["vss"])
            if MACRO_POWER_LAYER not in lef_pin_layers(lef, pin)]


def lef_size(lef: Path) -> tuple[float, float]:
    m = re.search(r"^\s*SIZE\s+([\d.]+)\s+BY\s+([\d.]+)", lef.read_text(),
                  re.MULTILINE)
    if not m:
        raise CheckError(f"{lef} carries no SIZE")
    return float(m.group(1)), float(m.group(2))


def lef_origin(lef: Path) -> tuple[float, float]:
    """The LEF macro's ORIGIN; (0, 0) when it gives none."""
    m = re.search(r"^\s*ORIGIN\s+(\S+)\s+(\S+)\s*;", lef.read_text(),
                  re.MULTILINE)
    return (float(m.group(1)), float(m.group(2))) if m else (0.0, 0.0)


def gds_extent(gds: Path, cell: str) -> tuple[float, float]:
    """Width and height of everything drawn in the cell. magic's LEF SIZE
    follows the cell's declared boundary, so metal drawn past it would not
    show in lef_size; the tile has to hold the drawn extent."""
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(gds))
    box = layout.cell(cell).dbbox()
    return round(box.width(), 3), round(box.height(), 3)


def macro_size(lef: Path, gds: Path, cell: str) -> tuple[float, float]:
    """The larger of the LEF SIZE and the drawn extent, per axis."""
    return tuple(max(a, b) for a, b in zip(lef_size(lef),
                                           gds_extent(gds, cell)))


ROW_HEIGHT_UM = 3.92  # gf180 7-track std-cell row


def centre(die_area: str, w: float, h: float) -> list[float] | None:
    """Lower-left that centres a w x h macro in the die, on the gf180
    7-track site grid (0.56 um) and row pitch (3.92 um); None when the
    macro is larger than the die."""
    _x0, _y0, dx, dy = (float(v) for v in die_area.split())
    if w > dx or h > dy:
        return None
    return [round(round((dx - w) / 2 / 0.56) * 0.56, 2),
            round(round((dy - h) / 2 / ROW_HEIGHT_UM) * ROW_HEIGHT_UM, 2)]


def row_past(die_area: str, y: float, h: float,
             halo: float = ttlib.MACRO_PDN_HALO_UM) -> bool:
    """Whether a full-width std-cell row of the core runs below or above a
    macro `h` high at `y`, grown by its PDN halo. The tile has no Metal5,
    so its only horizontal power is the rows' Metal1 rails, which the PDN
    cuts at the halo: with every row cut, the grid on the macro's two sides
    is not joined and the harden ends in PSM-0069. The core's margins are
    the template's *_MARGIN_MULT, in rows."""
    template = ttlib.load_template_config()
    dy = float(die_area.split()[3])
    bottom = float(template["BOTTOM_MARGIN_MULT"]) * ROW_HEIGHT_UM
    top = dy - float(template["TOP_MARGIN_MULT"]) * ROW_HEIGHT_UM
    rows = int((top - bottom) / ROW_HEIGHT_UM + 1e-6)
    return rows > 0 and (
        bottom + ROW_HEIGHT_UM <= y - halo + 1e-6
        or bottom + (rows - 1) * ROW_HEIGHT_UM >= y + h + halo - 1e-6)


def row_location(die_area: str, h: float, start: list[float]
                 ) -> list[float] | None:
    """`start` (centre's lower-left) where it leaves a full-width row
    (row_past); else, x kept, the y on the row grid nearest start's that
    does and keeps the macro in the die, the lower of two equally near;
    None when no y does."""
    if row_past(die_area, start[1], h):
        return start
    dy = float(die_area.split()[3])
    grid = [round(k * ROW_HEIGHT_UM, 2)
            for k in range(int((dy - h) / ROW_HEIGHT_UM + 1e-6) + 1)]
    for y in sorted(grid, key=lambda v: (round(abs(v - start[1]), 2), v)):
        if row_past(die_area, y, h):
            return [start[0], y]
    return None


def pad_signals(iface: dict) -> set[str]:
    """Lowercase names of the interface signals marked `pad: true`: a d2a
    signal that goes to the analog macro and ALSO stays on its tt_pins
    pad (debug visibility), so the top keeps its tt_pins entry and the
    SDC keeps naming the pad."""
    return ttlib.interface_pad_signals(iface)


def crossing_pins(dspec: dict, macro: dict,
                  pads: frozenset | set = frozenset()) -> dict[str, str]:
    """{standalone TT pin bit: macro instance pin} for every crossing signal
    the digital spec's tt_pins put on a pad: in the standalone harden that
    signal enters (or leaves) on, say, ui_in[3]; in the top it is the
    macro's pin u_analog/vco_out. A width-N port's bit k is pad bit lo+k
    and macro pin <name>[k]. A crossing signal with no tt_pins entry has
    nothing to rewrite."""
    tt_pins = {k.lower(): v for k, v in (dspec.get("tt_pins") or {}).items()}
    out: dict[str, str] = {}
    for pin, port in macro["pins"].items():
        expr = tt_pins.get(port.lower())
        if expr is None or port.lower() in pads:
            continue
        p = ttlib.parse_pin_expr(expr)
        at = f"{macro['instance']}/{pin}"
        if p["hi"] is None:
            out[p["base"]] = at
        elif p["hi"] == p["lo"]:
            out[f"{p['base']}[{p['lo']}]"] = at
        else:
            out.update({f"{p['base']}[{p['lo'] + k}]": f"{at}[{k}]"
                        for k in range(p["hi"] - p["lo"] + 1)})
    return out


def _tcl_words(text: str, i: int) -> tuple[list[tuple[str, str]], int]:
    """The Tcl words of a command from text[i] to its closing `]`, as
    (kind, word) with kind brace, quote or bare, and the index of that
    `]`. A bare word may hold a nested [...] (it is kept whole)."""
    words, n = [], len(text)
    while i < n:
        c = text[i]
        if c in " \t\n" or text.startswith("\\\n", i):
            i += 2 if c == "\\" else 1
            continue
        if c == "]":
            return words, i
        if c in "{\"":
            close, depth, j = ("}" if c == "{" else "\""), 0, i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if c == "{" and text[j] == "{":
                    depth += 1
                elif text[j] == close:
                    if depth == 0:
                        break
                    depth -= 1
                j += 1
            words.append(("brace" if c == "{" else "quote", text[i + 1:j]))
            i = j + 1
            continue
        depth, j = 0, i
        while j < n:
            if text[j] == "\\":
                j += 2
                continue
            if text[j] == "[":
                depth += 1
            elif text[j] == "]":
                if depth == 0:
                    break
                depth -= 1
            elif text[j] in " \t\n" and depth == 0:
                break
            j += 1
        words.append(("bare", text[i:j]))
        i = j
    raise CheckError("an SDC [get_ports ...] has no closing ]")


def rewrite_crossing_ports(text: str, cross: dict[str, str]) -> str:
    """`text` (a design SDC against the standalone wrapper) with every
    crossing pad bit a [get_ports ...] names exactly moved onto its macro
    pin: [get_ports {ui_in[3]}] becomes [get_pins {u_analog/vco_out}], and
    a list naming other ports too becomes the concat of the two. Patterns
    (ui_in[*]) are left alone: they still match the top's own ports. A
    crossing bit still named anywhere else in a command is a refusal, since
    in the top that port reaches nothing."""
    out, pos = [], 0
    for m in re.finditer(r"\[\s*get_ports\b", text):
        if m.start() < pos:
            continue
        words, end = _tcl_words(text, m.end())
        opts = [w for k, w in words if k == "bare" and w.startswith("-")]
        names = [name for k, w in words
                 if not (k == "bare" and w.startswith("-"))
                 for name in (w.split() if k == "brace"
                              else [w.replace("\\[", "[")
                                     .replace("\\]", "]")])]
        pins = [cross[n] for n in names if n in cross]
        if not pins:
            continue
        ports = [n for n in names if n not in cross]
        flags = "".join(f" {o}" for o in opts)
        got = f"[get_pins{flags} {{{' '.join(pins)}}}]"
        if ports:
            got = (f"[concat [get_ports{flags} {{{' '.join(ports)}}}] "
                   f"{got}]")
        out += [text[pos:m.start()], got]
        pos = end + 1
    out.append(text[pos:])
    new = "".join(out)
    left = [(bit, cmd) for cmd in ttlib._sdc_commands(new) for bit in cross
            if re.search(r"(?<![\w/])" + re.escape(bit).replace(
                r"\[", r"\\?\[").replace(r"\]", r"\\?\]") + r"(?!\w)", cmd)]
    if left:
        bit, cmd = left[0]
        raise CheckError(
            f"digital/harden/{ttlib.HARDEN_SDC_NAME} names {bit}, which in "
            f"the top is the macro pin {cross[bit]}, outside a [get_ports "
            f"...] top_harden can move ({cmd!r}); write the top's own SDC "
            f"at {TOP_SDC_NAME} in the msde workspace")
    return new


def top_sdc(ws: Path, dspec: dict, macro: dict,
            pads: frozenset | set = frozenset()) -> str | None:
    """The text of top/harden/constraints.sdc, or None when there is none
    to write: the integrator's <ws>/top.sdc as it is, else the digital
    side's harden/constraints.sdc with its crossing ports on the macro's
    pins (rewrite_crossing_ports). A spec with more than one clock domain
    and neither file is a refusal here, naming both, rather than
    check_harden's about a file under top/ no one can write."""
    own = ws / TOP_SDC_NAME
    if own.is_file():
        return own.read_text(encoding="utf-8")
    dsdc = ws / "digital" / "harden" / ttlib.HARDEN_SDC_NAME
    if dsdc.is_file():
        head = (f"# Generated by check_top_harden.py from digital/harden/"
                f"{ttlib.HARDEN_SDC_NAME}, each crossing port moved onto "
                f"the macro's pin; write {TOP_SDC_NAME} in the msde "
                "workspace to give the top its own.\n")
        return head + rewrite_crossing_ports(
            dsdc.read_text(encoding="utf-8"),
            crossing_pins(dspec, macro, pads))
    domains = (dspec.get("clock") or {}).get("domains") or []
    if isinstance(domains, list) and len(domains) > 1:
        raise CheckError(
            f"the digital spec's clock.domains {domains} names more than one "
            f"clock but neither {TOP_SDC_NAME} nor digital/harden/"
            f"{ttlib.HARDEN_SDC_NAME} exists - write {TOP_SDC_NAME} in the "
            "msde workspace with the other clocks against the top's "
            f"ports and the macro's pins ({macro['instance']}/<pin>)")
    return None


def top_override(ws: Path) -> dict:
    """The top's harden config override: the integrator's
    <ws>/top.override.json when there is one, else the digital side's
    harden/config.override.json, so a knob the digital harden needed
    (SYNTH_BUFFER_CELL, RSZ_DONT_TOUCH_RX on a clock pad) holds in the top
    too; {} when neither exists. Both are validated as
    ttlib.load_harden_override validates the digital one, so a key the
    template or the engine owns is refused here, naming the file
    (the TTError message, which already carries the path)."""
    for rel in (TOP_OVERRIDE_NAME,
                f"digital/harden/{ttlib.HARDEN_OVERRIDE_NAME}"):
        path = ws / rel
        if path.is_file():
            try:
                return ttlib.load_harden_override(path)
            except ttlib.TTError as exc:
                raise CheckError(str(exc)) from None
    return {}


# the macro_lib gate's output is not the current lib view: a design finding
# (run the gate), not a refusal
MACRO_LIB_OWED = ("macro_lib_missing", "macro_lib_stale")


def macro_abstract(ws: Path, analog: Path, macro: dict, top: Path) -> dict | None:
    """The macro_lib gate's output delivered into top/macros, with the clock
    ceilings read again from the record (a record re-run after the gate must
    count); None when the macro has no crossing pin and the analog spec
    declares no macro_timing. Raises macrolib.Refused of a MACRO_LIB_OWED kind
    when the gate's output is missing or was characterised on another netlist
    or includes (#177): every macro with a crossing pin owes the lib view."""
    import check_macro_lib
    # analog_macro has already read this side; a missing file is that gate's
    section = (check_macro_lib.declared(ws)
               if (analog / "spec" / "spec.yaml").is_file() else None)
    if section is None:
        pins = sorted(check_macro_lib.crossing_pins(ws))
        if not pins:
            return None
        raise macrolib.Refused(
            "macro_lib_missing",
            f"the analog macro has crossing pins {pins} and "
            "analog/spec/spec.yaml declares no macro_timing, so there is no lib "
            "view for STA; declare it and run the macro_lib gate")
    try:
        mt = macrolib.parse_spec(section, macro["cell"],
                                 check_macro_lib.crossing_pins(ws))
        _cell, schematic = check_macro_lib.schematic_of(analog)
        macrolib.check_current(ws, mt, analog, schematic)
        libs = macrolib.deliver(ws, macro["cell"], top / "macros")
        ceilings = macrolib.clock_ceilings(mt, analog)
    except macrolib.Refused as exc:
        if exc.kind in MACRO_LIB_OWED:
            raise
        raise CheckError(str(exc)) from exc
    macro["files"].update({f"lib_{k}": v for k, v in libs.items()})
    # a non-clock output's net is don't-touch for the resizer (#191, ttlib.
    # dont_touch_rx; run() reads the net on each from synthesis); a clock's
    # stays repairable for CTS and is proven by name after (macro_clock_proof)
    macro["dont_touch_pins"] = sorted(
        pin for pin in mt.outputs if pin not in mt.clocks)
    macro["clock_pins"] = sorted(mt.clocks)
    return {"ceilings": ceilings}


def macro_clock_problems(ws: Path, abstract: dict | None, macro: dict,
                         sdc: str | None, top: Path, dspec: dict) -> list[dict]:
    """Each way the top SDC's clocks on macro pins disagree with the analog
    side's record. With no abstract, any clock on a macro pin is itself the
    problem: its period can only be a typed number."""
    prefix = macro["instance"] + "/"
    if abstract is None:
        on_macro = [c for c in ttlib._sdc_commands(sdc or "")
                    if c.startswith("create_clock") and prefix in c]
        return [{"kind": "macro_clock_undeclared", "pin": None, "msg":
                 f"the top SDC creates a clock on the macro ({c!r}) and "
                 "analog/spec/spec.yaml declares no macro_timing, so its period "
                 "follows no record"} for c in on_macro]
    if not abstract["ceilings"] and not sdc:
        return []
    if sdc is None:
        return [{"kind": "macro_clock_undefined", "pin": pin, "msg":
                 f"the macro sources {pin} and the top has no SDC to clock it"}
                for pin in abstract["ceilings"]]
    clock = dspec.get("clock") or {}
    env = {"CLOCK_PERIOD": clock.get("period_ns", 0),
           "CLOCK_PORT": ttlib.clock_port(dspec) or "clk"}
    try:
        return macrolib.check_sdc(top / "harden" / ttlib.HARDEN_SDC_NAME,
                                  top / "macros", macro["cell"],
                                  abstract["ceilings"], macro["instance"],
                                  ws / "log" / "macro_lib", env)
    except macrolib.Refused as exc:
        raise CheckError(str(exc)) from exc


def assemble(ws: Path) -> tuple[Path, dict]:
    """Build top/ from the two nested workspaces; return its path and spec.
    A macro larger than the tile comes back with location None, and a ua
    map off the template with `ua_problems`, both with no spec.yaml written
    - design findings, not refusals."""
    digital = nested(ws, "digital", "vde")
    analog = nested(ws, "analog", "ade")
    iface = _yaml(ws / "interface.yaml", "interface.yaml")
    signals = {s["name"].lower(): s["direction"]
               for s in iface.get("signals") or []}
    if not signals:
        raise CheckError("interface.yaml names no signals")
    widths = {s["name"].lower(): int(s.get("width", 1))
              for s in iface.get("signals") or []}
    ua = {str(p).lower(): k for p, k in (iface.get("ua_pins") or {}).items()}

    dspec = _yaml(digital / "spec" / "spec.yaml", "digital spec.yaml")
    ports = {p.lower(): p for p in dspec.get("ports") or {}}
    missing = sorted(set(signals) - set(ports))
    if missing:
        raise CheckError(f"interface.yaml names {missing}, which the digital "
                         "spec.yaml's ports do not have")
    bad_width = sorted(
        s for s in signals
        if widths[s] != int(dspec["ports"][ports[s]].get("width", 1)))
    if bad_width:
        details = ", ".join(
            f"{s}: interface.yaml says {widths[s]}, spec.yaml's "
            f"{ports[s]} says {int(dspec['ports'][ports[s]].get('width', 1))}"
            for s in bad_width)
        raise CheckError(
            "interface.yaml's width does not match the digital spec.yaml "
            f"port's own width for {bad_width} ({details}); fix one of the "
            "two - a silent mismatch would pad or truncate the signal in "
            "the assembled top Verilog")

    top = ws / TOP_DIR
    if top.exists():
        shutil.rmtree(top)
    (top / "spec").mkdir(parents=True)
    shutil.copytree(digital / "rtl", top / "rtl")

    macro = analog_macro(analog, signals, top / "macros", ua, widths)
    macro["pins"] = {pin: ports[pin] for pin in macro["pins"]}
    size = macro_size(Path(macro["files"]["lef"]),
                      Path(macro["files"]["gds"]), macro["cell"])
    pads = pad_signals(iface)
    tspec = ttlib.macro_top_spec(dspec, macro, set(signals) - pads,
                                 iface.get("tiles"))
    tiles = ttlib.spec_tiles(tspec)
    macro["location"] = centre(ttlib.tile_die_area(tiles), *size)
    macro["size_um"] = list(size)
    if macro["location"] is None:
        return top, tspec
    # a ua map off the analog template is a design finding like a macro too
    # large (run() reports it), not a refusal
    tspec["ua_problems"] = ttlib.validate_ua_pins(tspec, tiles)
    if tspec["ua_problems"]:
        return top, tspec
    del tspec["ua_problems"]
    # nor is a macro that leaves the rows no way past it
    placed = row_location(ttlib.tile_die_area(tiles), size[1],
                          macro["location"])
    if placed is None:
        tspec["row_blocked"] = {"halo": ttlib.MACRO_PDN_HALO_UM}
        return top, tspec
    macro["location"] = placed
    # a supply the tile's stripes can't reach is a design finding too
    if not unpowered_supplies(macro):
        die = ttlib.tile_die_area(tiles)
        try:
            pdn = ttlib.tile_pdn(layoutlib.pdk_root())
            stripes = ttlib.tile_power_stripes(die, pdn)
        except ttlib.TTError as exc:
            raise CheckError(str(exc)) from exc
        placed = power_location(macro, die, macro["location"], stripes,
                                pdn["PDN_VWIDTH"] / 2, pdn["PDN_VPITCH"])
        if placed is None:
            tspec["power_unreached"] = {
                "width": pdn["PDN_VWIDTH"], "halo": ttlib.MACRO_PDN_HALO_UM,
                "step": pdn["PDN_VWIDTH"] + pdn["PDN_VSPACING"]}
            return top, tspec
        macro["location"] = placed
    problems = ttlib.validate_tt_pins(tspec)
    if problems:
        raise CheckError("the assembled top's pins do not fit: "
                         + "; ".join(problems))
    try:
        abstract = macro_abstract(ws, analog, macro, top)
    except macrolib.Refused as exc:
        tspec["macro_lib_problems"] = [{"kind": exc.kind, "msg": str(exc)}]
        return top, tspec
    sdc = top_sdc(ws, dspec, macro, pads)
    if sdc is not None:
        if abstract:
            sdc = macrolib.period_table_tcl(abstract["ceilings"]) + sdc
        (top / "harden").mkdir(exist_ok=True)
        sdc_path = top / "harden" / ttlib.HARDEN_SDC_NAME
        sdc_path.write_text(sdc, encoding="utf-8")
    override = top_override(ws)
    if override:
        (top / "harden").mkdir(exist_ok=True)
        (top / "harden" / ttlib.HARDEN_OVERRIDE_NAME).write_text(
            json.dumps(override, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
    tspec["macro_clock_problems"] = macro_clock_problems(
        ws, abstract, macro, sdc, top, dspec)
    if tspec["macro_clock_problems"]:
        return top, tspec
    del tspec["macro_clock_problems"]
    write_top_spec(top, tspec)
    return top, tspec


def write_top_spec(top: Path, tspec: dict) -> None:
    """top/spec/spec.yaml, with the macro's files relative to top/, as
    check_harden and top_lvs read them: the spec is committed with the
    block, the machine's path is not."""
    on_disk = {**tspec, "macros": [
        {**m, "files": {k: os.path.relpath(v, top)
                        for k, v in m["files"].items()}}
        for m in tspec["macros"]]}
    (top / "spec" / "spec.yaml").write_text(
        yaml.safe_dump(on_disk, sort_keys=False), encoding="utf-8")


# The synthesis probe (#191): LibreLane run to this step under its own tag,
# so the net on each don't-touch macro pin is read, not guessed, before
# repair_design ever sees the design.
PROBE_STEP = "Yosys.Synthesis"
PROBE_TAG = "probe"
# a plain or escaped Verilog identifier, optionally one bit of a bus
_NET = re.compile(r"(?:\\(\S+)|([A-Za-z_][\w$]*(?:\[\d+\])?))\Z")
# the step logs that set don't-touch right before a repair (gpl.tcl's own
# call comes first: a net missing there would loop in the next step)
DONT_TOUCH_LOGS = ("*-openroad-globalplacement/*.log",
                   "*-openroad-repairdesign*/*.log")
_DONT_TOUCH_LINE = re.compile(r"Net '(.*?)' matched don't touch regular")


def macro_pin_nets(netlist: str, cell: str, instance: str) -> dict | None:
    """{pin: net} of the macro instance in a yosys netlist, the net named as
    OpenROAD reads it (an escaped identifier without its backslash and
    closing space); a pin tied to a constant or a concatenation maps to
    None. None when the instance isn't in the netlist."""
    m = re.search(r"(?m)^\s*%s\s+%s\s*\((.*?)\);" % (re.escape(cell),
                                                     re.escape(instance)),
                  netlist, re.S)
    if not m:
        return None
    return _pin_nets(m.group(1))


def _pin_nets(body: str) -> dict:
    """{pin: net} of one instance's connection list, as macro_pin_nets says."""
    nets = {}
    for pin, net in re.findall(r"\.\\?([^\s(]+)\s*\((\\\S+\s|[^()]*?)\s*\)",
                               body):
        whole = _NET.match(net.strip())
        nets[pin] = (whole.group(1) or whole.group(2)) if whole else None
    return nets


def resolve_dont_touch(netlist: str, macros: list[dict]) -> tuple[dict, list]:
    """{instance: {pin: net}} for every macro's dont_touch_pins, and the
    violations (macro_net_unresolved) for a pin with no single net."""
    resolved, violations = {}, []
    for m in macros:
        pins = m.get("dont_touch_pins") or []
        if not pins:
            continue
        nets = macro_pin_nets(netlist, m["cell"], m["instance"]) or {}
        resolved[m["instance"]] = {}
        for pin in pins:
            if nets.get(pin):
                resolved[m["instance"]][pin] = nets[pin]
                continue
            violations.append(checklib.violation(
                "top_harden", "error", None, m["cell"], "macro_net_unresolved",
                [pin], f"the synthesized netlist has no single net on "
                f"{m['instance']}/{pin} (instance or pin missing, or tied to "
                "a constant or concatenation), so the resizer can't be told "
                "to leave it alone and repair_design would buffer the "
                "macro's output until it runs out of memory (#191)", SCRIPT))
    return resolved, violations


def resolve_clock_nets(netlist: str, macros: list[dict]) -> tuple[dict, list]:
    """{instance: {pin: net}} for every macro's clock_pins, and the violations
    (macro_clock_net_unresolved) for a pin with no single net."""
    resolved, violations = {}, []
    for m in macros:
        pins = m.get("clock_pins") or []
        if not pins:
            continue
        nets = macro_pin_nets(netlist, m["cell"], m["instance"]) or {}
        resolved[m["instance"]] = {p: nets[p] for p in pins if nets.get(p)}
        violations += [checklib.violation(
            "top_harden", "error", None, m["cell"],
            "macro_clock_net_unresolved", [pin],
            f"the synthesized netlist has no single net on {m['instance']}/"
            f"{pin} (instance or pin missing, or tied to a constant or "
            "concatenation), so the clock can't be followed to its sinks "
            "(#191)", SCRIPT) for pin in pins if not nets.get(pin)]
    return resolved, violations


def dont_touch_unset(run_dir: Path, macros: list[dict]) -> list:
    """macro_net_not_dont_touch for each resolved net that a don't-touch
    step of the run did not report as matched, and macro_net_unresolved
    when the run's own synthesis put another net on the pin than the
    probe's."""
    violations = []
    want = {(m["cell"], m["instance"], pin): net for m in macros
            for pin, net in (m.get("dont_touch_nets") or {}).items()}
    if not want:
        return violations
    synth = sorted(run_dir.glob("*-yosys-synthesis/*.nl.v"))
    if synth:
        text = synth[0].read_text(encoding="utf-8", errors="replace")
        for (cell, inst, pin), net in sorted(want.items()):
            got = (macro_pin_nets(text, cell, inst) or {}).get(pin)
            if got != net:
                violations.append(checklib.violation(
                    "top_harden", "error", None, cell, "macro_net_unresolved",
                    [pin], f"the harden's synthesis put {got!r} on "
                    f"{inst}/{pin}, the probe {net!r}: the don't-touch "
                    f"rule named the wrong net (#191)", SCRIPT))
    for log in sorted(p for g in DONT_TOUCH_LOGS for p in run_dir.glob(g)):
        matched = {n.replace("\\", "") for n in _DONT_TOUCH_LINE.findall(
            log.read_text(encoding="utf-8", errors="replace"))}
        for (cell, inst, pin), net in sorted(want.items()):
            if net not in matched:
                violations.append(checklib.violation(
                    "top_harden", "error", str(log.relative_to(run_dir)),
                    cell, "macro_net_not_dont_touch", [pin],
                    f"{log.parent.name} did not set {inst}/{pin}'s net "
                    f"{net!r} don't-touch: RSZ_DONT_TOUCH_RX missed it, and "
                    "repair_design may buffer it until the job runs out of "
                    "memory (#191)", SCRIPT))
    return violations


# TritonCTS's names for what it inserts: clkbuf_0_<net>, clkbuf_2_1__f_<net>,
# clkbuf_leaf_3_<net>, and for a tree split around macros clkbuf_regs_0_<clock>
# and delaybuf_0_<clock>, whose inner tree is <net>_regs. clkload<n> is a dummy
# load with no fanout. `<inverter>__<n>` is CTS's clone of a clock inverter,
# one per sink.
CTS_LOG = "*-openroad-cts/*.log"
_CTS_CLOCK_NET = re.compile(r'Net "(.*?)" found for clock "(.*?)"')
_CTS_BUFFER = re.compile(r"(?:clkbuf_(?:\d+_(?:\d+__f_)?|leaf_\d+_|regs_\d+_)"
                         r"|delaybuf_\d+_)(.+)")
_CTS_LOAD = re.compile(r"clkload\d+")
_CTS_CLONE = re.compile(r"(.+)__\d+")
_BUFFER_CELL = re.compile(r"__(?:clk)?(?:buf|dly)\w*_\d+$")
_NO_FANOUT_CELL = re.compile(r"__(?:antenna|diode)")
_NETLIST_CELL = re.compile(r"(?m)^\s*(\S+)\s+(\\\S+|[A-Za-z_]\S*)\s*\((.*?)\)\s*;",
                           re.S)

_NETLIST_ASSIGN = re.compile(r"(?m)^\s*assign\s+(.+?)\s*=\s*(.+?)\s*;")


def netlist_cells(netlist: str) -> list[tuple[str, str, dict]]:
    """(cell, instance, {pin: net}) of each instance in a yosys or OpenROAD
    netlist, names as OpenROAD reads them; an `assign`, which joins two nets
    by name, is a cell of its own for clock_walk to refuse."""
    cells = [(cell, inst.lstrip("\\"), _pin_nets(body))
             for cell, inst, body in _NETLIST_CELL.findall(netlist)
             if cell != "module"]
    for lhs, rhs in _NETLIST_ASSIGN.findall(netlist):
        lhs, rhs = lhs.strip().lstrip("\\"), rhs.strip().lstrip("\\")
        cells.append(("assign", f"assign {lhs}", {"lhs": lhs, "rhs": rhs}))
    return cells


def clock_walk(cells: list, source: tuple[str, str], net: str,
               names: set[str]) -> tuple[set, list, list]:
    """From `net` on the `source` (instance, pin), through each buffer CTS
    named for one of `names`: the leaf (instance, pin)s, those buffers, and
    each other buffer on the way, which proves nothing and ends the walk
    there. An inverter or gate is a leaf: past it is another net."""
    leaves, ours, stray = set(), [], []
    todo, nets = [net], {net}
    while todo:
        here = todo.pop()
        for cell, inst, pins in cells:
            for pin, on in pins.items():
                if on != here or (inst, pin) == source or inst in ours:
                    continue
                if cell == "assign":
                    stray.append(inst)
                    continue
                if _NO_FANOUT_CELL.search(cell) or _CTS_LOAD.fullmatch(inst):
                    continue
                if not _BUFFER_CELL.search(cell):
                    leaves.add((inst, pin))
                    continue
                named = _CTS_BUFFER.fullmatch(inst)
                if not named or named.group(1) not in names or len(pins) != 2:
                    stray.append(inst)
                    continue
                ours.append(inst)
                for out in pins.values():
                    if out and out not in nets:
                        nets.add(out)
                        todo.append(out)
    return leaves, sorted(ours), sorted(set(stray))


def macro_clock_proof(run_dir: Path, macros: list[dict]) -> tuple[dict, list]:
    """{<instance>/<pin>: what was proven} for each macro clock output whose
    net (`clock_nets`, from the synthesis probe) is walked by name through
    the deepest netlist the run reached, and the violations: the net changed
    or CTS never saw it (macro_clock_net_unresolved), or a buffer or leaf
    the walk can't account for (macro_clock_buffer_unproven)."""
    want = [(m["cell"], m["instance"], pin, net) for m in macros
            for pin, net in (m.get("clock_nets") or {}).items()]
    synth = sorted(run_dir.glob("*-yosys-synthesis/*.nl.v"))
    if not want or not synth:  # no netlist: the flow's own failure says why
        return {}, []
    steps = sorted(run_dir.glob("[0-9]*/*.nl.v"),
                   key=lambda p: int(p.parent.name.split("-")[0]))
    finals = sorted(run_dir.glob("final/nl/*.nl.v"))
    deepest = (finals or steps or synth)[-1]
    read = lambda p: p.read_text(encoding="utf-8", errors="replace")
    synth_cells = netlist_cells(read(synth[0]))
    cells = netlist_cells(read(deepest))
    where = str(deepest.relative_to(run_dir))
    cts = sorted(run_dir.glob(CTS_LOG))
    clock_of = dict(_CTS_CLOCK_NET.findall(read(cts[0]))) if cts else {}
    proof, violations = {}, []
    for cell, inst, pin, net in want:
        name = f"{inst}/{pin}"
        for label, got_cells in (("harden's synthesis", synth_cells),
                                 (where, cells)):
            got = next((pins.get(pin) for c, i, pins in got_cells
                        if (c, i) == (cell, inst)), None)
            if got != net:
                violations.append(checklib.violation(
                    "top_harden", "error", where, cell,
                    "macro_clock_net_unresolved", [pin],
                    f"{label} put {got!r} on {name}, the probe {net!r}: the "
                    "clock's net was renamed, so nothing proves what drives "
                    "its sinks (#191)", SCRIPT))
                break
        else:
            source = (inst, pin)
            want_leaves, _, synth_stray = clock_walk(synth_cells, source, net,
                                                     set())
            clock = clock_of.get(net)
            if want_leaves and clock is None and (cts or finals):
                violations.append(checklib.violation(
                    "top_harden", "error",
                    str(cts[0].relative_to(run_dir)) if cts else where, cell,
                    "macro_clock_net_unresolved", [pin],
                    f"CTS did not name {net!r} ({name}) as a clock's net, so "
                    "the resizer treats it as data and repair_design may "
                    "buffer it until the job runs out of memory (#191)",
                    SCRIPT))
                continue
            names = {net, f"{net}_regs"}
            if clock:
                names |= {clock, f"{clock}_regs"}
            leaves, buffers, stray = clock_walk(cells, source, net, names)
            stray = sorted(set(stray) | set(synth_stray))
            kept = {i for i, _ in want_leaves}
            leaves = {(_clone_of(i, kept), p) for i, p in leaves}
            if stray:
                violations.append(checklib.violation(
                    "top_harden", "error", where, cell,
                    "macro_clock_buffer_unproven", [pin],
                    f"{name} reaches buffer(s) {stray} that CTS did not name "
                    f"for {net!r}: the clock's path to its sinks is not "
                    "proven (#191)", SCRIPT))
            elif leaves != want_leaves:
                violations.append(checklib.violation(
                    "top_harden", "error", where, cell,
                    "macro_clock_buffer_unproven", [pin],
                    f"{name}'s net reaches different pins than synthesis put "
                    f"on it: lost {sorted(want_leaves - leaves)}, gained "
                    f"{sorted(leaves - want_leaves)} (#191)", SCRIPT))
            else:
                proof[name] = {"net": net, "clock": clock, "buffers": buffers,
                               "sinks": len(leaves), "netlist": where}
    return proof, violations


def _clone_of(inst: str, kept: set[str]) -> str:
    """The synthesized instance CTS cloned `inst` from, else `inst`."""
    clone = _CTS_CLONE.fullmatch(inst)
    return clone.group(1) if clone and clone.group(1) in kept else inst


# Tiny Tapeout's pin check (tt-support-tools precheck/pin_check.py): every
# power port runs from within this far of the tile's bottom edge to within
# this far of its top
POWER_PORT_EDGE_UM = 10.0
POWER_PINS = ("VPWR", "VGND", "VDPWR", "VAPWR")


def trim_power_pins(lef: Path) -> list[str]:
    """Move each power port the macro cuts short to the LEF's OBS, in place,
    and return what moved ("<pin> <layer> x0 y0 x1 y1").

    The tile's Metal4 stripes stop at the analog macro's halo, so a stripe
    over the macro comes out of the PDN as two ports, one from each edge to
    the macro, and the precheck fails every power port that does not run
    edge to edge. The short pieces stay power metal (the standard-cell rails
    tie them to the full stripes) but are no longer pins: their rectangles
    go to OBS so nothing routes over them. A pin all of whose ports are
    short is left as it is, for the precheck to name."""
    lines = lef.read_text(encoding="utf-8").splitlines(keepends=True)
    height = None
    for line in lines:
        m = re.match(r"\s*SIZE\s+([\d.]+)\s+BY\s+([\d.]+)", line)
        if m:
            height = float(m.group(2))
            break
    if height is None:
        return []

    def short(port: list[str]) -> bool:
        ys = [(float(m.group(2)), float(m.group(4))) for line in port
              for m in [re.match(r"\s*RECT\s+([\d.-]+)\s+([\d.-]+)\s+"
                                 r"([\d.-]+)\s+([\d.-]+)", line)] if m]
        return bool(ys) and not (
            min(y0 for y0, _ in ys) <= POWER_PORT_EDGE_UM
            and max(y1 for _, y1 in ys) >= height - POWER_PORT_EDGE_UM)

    out, obs, moved = [], [], []
    i = 0
    while i < len(lines):
        m = re.match(r"\s*PIN\s+(\S+)\s*$", lines[i])
        if not m or m.group(1) not in POWER_PINS:
            out.append(lines[i])
            i += 1
            continue
        name = m.group(1)
        end = next(j for j in range(i, len(lines))
                   if re.match(rf"\s*END\s+{re.escape(name)}\s*$", lines[j]))
        head, ports, j = [], [], i
        while j < end:
            if re.match(r"\s*PORT\s*$", lines[j]):
                k = next(k for k in range(j, end)
                         if re.match(r"\s*END\s*$", lines[k]))
                ports.append(lines[j:k + 1])
                j = k + 1
            else:
                head.append(lines[j])
                j += 1
        keep = [p for p in ports if not short(p)]
        if not keep:
            keep = ports
        out += head + [line for p in keep for line in p] + [lines[end]]
        for p in ports:
            if any(p is k for k in keep):
                continue
            layer = None
            for line in p:
                lm = re.match(r"\s*LAYER\s+(\S+)", line)
                if lm:
                    layer = lm.group(1)
                    obs.append(f"      LAYER {layer} ;\n")
                rm = re.match(r"\s*RECT\s+(.*?)\s*;", line)
                if rm:
                    obs.append(f"        RECT {rm.group(1)} ;\n")
                    moved.append(f"{name} {layer} {rm.group(1)}")
        i = end + 1
    if not moved:
        return []
    at = next((n for n, line in enumerate(out)
               if re.match(r"\s*OBS\s*$", line)), None)
    if at is not None:
        out[at + 1:at + 1] = obs
    else:
        at = next(n for n in range(len(out) - 1, -1, -1)
                  if re.match(r"END\s+\S+\s*$", out[n])
                  and not out[n].startswith("END LIBRARY"))
        out[at:at] = ["  OBS\n", *obs, "  END\n"]
    lef.write_text("".join(out), encoding="utf-8")
    return moved


UA_PADS = 8  # every tt_um wrapper's `inout wire [7:0] ua`


def analog_pad_pins(macros: list[dict]) -> frozenset:
    """The pins on the top's analog pad nets, as the signoff STA's
    checks.rpt names them: every ua[k] port and each macro pin routed to
    one (<instance>/<pin>)."""
    return frozenset([f"ua[{k}]" for k in range(UA_PADS)] + [
        f"{m['instance']}/{pin}" for m in macros for pin in m.get("ua", {})])


FEED_NETS = (("VPWR", "vdd"), ("VGND", "vss"))


def em_ir_record(analog: Path) -> dict:
    """The analog side's recorded em_ir result (reports/recorded/
    gate-em_ir.json), when state.json holds it as a finished run (a pass,
    or a fail on its own limits, whose bench still ran and drew the
    block's current) that is fresh against the analog workspace as it is
    now and carries the supply currents; otherwise a CheckError, on which
    em_ir_supply runs the bench instead. top_harden reads the record
    rather than running the bench again (a block's transient em_ir bench
    takes minutes per corner); a record that no longer matches its inputs
    is stale by the same hashes every other gate is judged by, and is
    never loaded (#700)."""
    rerun = (f"run the analog side's em_ir gate (chip-flow gate --gate em_ir "
             f"--skill ade --workspace {analog.name}) and harden again")
    state = analog / "state.json"
    if not state.is_file():
        raise CheckError(f"no {state}: the analog side has no recorded "
                         f"em_ir result to load the macro's power feed "
                         f"with; {rerun}")
    data = checklib.load_json(state, "state.json")
    entry = (data.get("gates") or {}).get("em_ir") or {}
    if entry.get("status") not in ("pass", "fail"):
        raise CheckError(f"the analog side's em_ir gate is "
                         f"{entry.get('status') or 'not recorded'}, not a "
                         f"finished run, so the tile's power feed to the "
                         f"macro has no current to be judged at; {rerun}")
    verdict = statelib.freshness_report(data, analog)["gates"]["em_ir"]
    if not verdict.get("fresh"):
        why = ", ".join(verdict.get("changed_inputs") or []) or \
            "stale marks or strength"
        raise CheckError(f"the analog side's em_ir record is stale ({why}), "
                         f"so the current it gives the macro's power feed "
                         f"may not be the block's; {rerun}")
    path = analog / "reports" / "recorded" / "gate-em_ir.json"
    rec = checklib.load_json(path, "gate-em_ir.json") if path.is_file() \
        else {}
    ts = (entry.get("last") or {}).get("ts")
    if rec.get("recorded_ts") != ts:
        raise CheckError(f"{path} is not the em_ir result state.json "
                         f"records (ts {rec.get('recorded_ts')!r}, not "
                         f"{ts!r}); {rerun}")
    # gate.py records what a check reports beyond the standard envelope
    # under "facts", so the bench's supply currents are there, not at the
    # record's top level
    facts = rec.get("facts") or {}
    if "supply_ma_worst" not in facts:
        raise CheckError(f"the analog side's em_ir record ({ts}) predates "
                         f"the supply currents the macro's power feed is "
                         f"judged at; {rerun}")
    return {**facts, "status": rec.get("status"), "recorded_ts": ts}


def em_ir_supply(analog: Path) -> dict:
    """The analog block's em_ir supply currents: its fresh em_ir record
    when there is one (em_ir_record), else its em_ir bench run here
    on the block as it is now (check_analog_em_ir). A block whose
    transient bench takes minutes per corner hardens its top from the record
    without running it again; a block with no fresh record (a scratch copy,
    an edited bench) is loaded with what its bench draws now, never with a
    stale record. `from` says which: the record's ts, or "bench"."""
    try:
        rec = em_ir_record(analog)
    except CheckError as exc:
        why = str(exc).split("; run the analog side")[0]
        import check_analog_em_ir
        try:
            payload, _out = check_analog_em_ir.run(
                ["--workspace", str(analog)])
        except CheckError as exc2:
            raise CheckError(
                f"{why}, and the analog block's em_ir bench, which gives the "
                "current the tile's power feed to the macro is judged at, "
                f"did not run here either: {exc2}") from exc2
        return {**payload, "from": "bench"}
    return {**rec, "from": rec.get("recorded_ts")}


def macro_supply_ma(ws: Path, spec: dict) -> dict:
    """{instance: {VPWR: mA, VGND: mA, corner, ir: {VPWR: mA, VGND: mA},
    tran: bool}}: the current the analog block's em_ir bench draws through
    its supply pins at its worst corner (check_analog_em_ir's
    supply_ma_worst), from the analog side's fresh em_ir record or, with
    none, its bench run now (em_ir_supply). VPWR carries the vdd pin's
    current; VGND, which the bench grounds, carries everything the bench's
    sources put into the block's pins (no less than vdd's). A block with a
    transient bench is loaded with the larger of that and its transient's
    current (supply_tran_worst): VPWR/VGND, which the wires and vias are
    judged at, take the pulsed rules' one current (emirlib.pulsed_stat of
    the mean, RMS and peak), and `ir`, which the drop is taken at, the peak.
    A bench that drives no current into the vdd pin, or draws none through
    it, is a refusal: the feed would be judged at no load and pass with
    nothing judged."""
    payload = em_ir_supply(ws / "analog")
    worst = payload.get("supply_ma_worst") or {}
    limits = emirlib.load_limits()
    out = {}
    for m in spec["macros"]:
        vdd = m["power"]["vdd"]
        row = worst.get(vdd)
        if row is None:
            raise CheckError(
                f"the analog block's em_ir bench drives no current into "
                f"{m['cell']}'s supply pin {vdd} (it reports {sorted(worst)}),"
                " so the tile's power feed to the macro has no load to be "
                f"judged at: drive {vdd} from a voltage source at the top of "
                "the em_ir bench (layout_ref/<cell>_emir_tb.cir)")
        ivdd = abs(row["ma"])
        ivss = max(ivdd, sum(max(0.0, r["ma"]) for r in worst.values()))
        load = {"VPWR": ivdd, "VGND": ivss, "corner": row["corner"],
                "ir": {"VPWR": ivdd, "VGND": ivss}, "tran": False,
                "from": payload.get("from")}
        tran = payload.get("supply_tran_worst")
        if tran:
            tvdd = tran["pins"].get(vdd)
            if tvdd is None:
                raise CheckError(
                    f"the analog block's transient em_ir bench drives no "
                    f"current into {m['cell']}'s supply pin {vdd}, so the "
                    "tile's power feed to the macro has no transient load "
                    f"to be judged at: drive {vdd} from a voltage source at "
                    "the top of layout_ref/<cell>_emir_tran_tb.cir")
            tvss = {k: max(tvdd[k], tran["return"][k]) for k in tvdd}
            for net, t in (("VPWR", tvdd), ("VGND", tvss)):
                load[net] = max(load[net], emirlib.pulsed_stat(
                    t["mean"], t["rms"], t["peak"], limits))
                load["ir"][net] = max(load["ir"][net], t["peak"])
            load["tran"] = True
        if load["VPWR"] <= 0:
            raise CheckError(
                f"the analog block's em_ir bench draws no current through "
                f"{m['cell']}'s supply pin {vdd} (0 mA at corner "
                f"{row['corner']}), so the tile's power feed to the macro "
                "would be judged at no load and pass with nothing judged: "
                f"bias the block in its em_ir bench as it runs on the tile, "
                f"with {vdd} drawing its operating current")
        out[m["instance"]] = load
    return out


def feed_check(odb: Path, work: Path, spec: dict, loads: dict,
               metrics: dict) -> tuple[dict, list]:
    """(facts, violations): each macro's supply current solved through the
    final layout's VPWR and VGND grids (feedlib); a wire or via over its
    em_limits.yaml limit, or the drop at the macro plus the flow's own
    ir__drop__worst over the IR budget, is `macro_feed_over` (#700)."""
    if not odb.is_file():
        raise CheckError(f"the finished harden wrote no {odb.name} under "
                         f"{odb.parent}: the macro's power feed can't be "
                         "solved")
    signoff = speclib.harden_signoff(spec) or {}
    rule = yamlio.safe_load(check_harden_gates().read_text(encoding="utf-8"))[
        "harden_metrics"]["ir__drop__worst"]
    pct = signoff.get("ir_budget_pct", rule["max_pct_vdd"])
    drop0 = metrics.get("ir__drop__worst")
    worst_v = metrics.get(rule["vdd_metric"])
    judged_ir = isinstance(drop0, (int, float)) and isinstance(
        worst_v, (int, float))
    limits, cuts = emirlib.load_limits(), feedlib.cut_table()
    facts, violations = {}, []
    for m in spec["macros"]:
        inst, load = m["instance"], loads[m["instance"]]
        try:
            solved = feedlib.probe(odb, inst, [n for n, _s in FEED_NETS],
                                   work / inst)
            rows = {net: feedlib.judge(
                net, solved, load[net] * 1e-3, POWER_PORT_EDGE_UM, limits,
                cuts, load.get("ir", {}).get(net, load[net]) * 1e-3)
                for net, _side in FEED_NETS}
        except feedlib.FeedError as exc:
            raise CheckError(f"the tile's power feed to {inst} was not "
                             f"solved: {exc}") from exc
        facts[inst] = {"corner": load["corner"],
                       "current_from": load.get("from"), **rows}
        for net, side in FEED_NETS:
            r, pin = rows[net], f"{inst}.{m['power'][side]}"
            what = (f"{pin}'s {r['current_ma']:.3g} mA (the em_ir bench's "
                    f"worst, corner {load['corner']}"
                    + ("; with its transient, the pulsed rules' current"
                       if load.get("tran") else "") + f") through {net}")
            w = r["worst_wire"]
            if w and w["ratio"] > 1:
                violations.append(checklib.violation(
                    "top_harden", "error", None, m["cell"], "macro_feed_over",
                    [net, pin], f"{what}: the {w['layer']} wire from "
                    f"({w['from_um'][0]:.2f}, {w['from_um'][1]:.2f}) to "
                    f"({w['to_um'][0]:.2f}, {w['to_um'][1]:.2f}) um, "
                    f"{w['width_um']:.2f} um wide, carries {w['ma']:.3g} mA, "
                    f"over its {w['limit_ma']:.3g} mA (em_limits.yaml); "
                    f"{r['wires_over']} {net} wire segment(s) are over. Feed "
                    "the macro from more stripes: a Metal4 stripe of each "
                    "supply across the macro's own strap, or a wider strap",
                    SCRIPT, net=net, segment=w))
            c = r["worst_cut"]
            if c and c["ratio"] > 1:
                violations.append(checklib.violation(
                    "top_harden", "error", None, m["cell"], "macro_feed_over",
                    [net, pin], f"{what}: the {c['cut']} array of "
                    f"{c['cuts']} cut(s) at ({c['at_um'][0]:.2f}, "
                    f"{c['at_um'][1]:.2f}) um carries {c['ma']:.3g} mA, over "
                    f"its {c['limit_ma']:.3g} mA (em_limits.yaml); "
                    f"{r['cuts_over']} {net} via(s) are over. Feed the macro "
                    "from more stripes so no one via carries it all",
                    SCRIPT, net=net, segment=c))
            if judged_ir:
                rail = worst_v + drop0
                limit = rail * pct / 100.0
                drop = r["drop_mv"] * 1e-3 + drop0
                r["ir_v"], r["ir_limit_v"] = round(drop, 6), round(limit, 6)
                if drop > limit:
                    violations.append(checklib.violation(
                        "top_harden", "error", None, m["cell"],
                        "macro_feed_over", [net, pin],
                        f"{what}: {r['drop_mv']:.3g} mV drop at the macro "
                        + (f"at its {r['ir_ma']:.3g} mA peak "
                           if load.get("tran") else "") +
                        f"plus the flow's ir__drop__worst {drop0:g} V is "
                        f"{drop:.3g} V, over {pct:g}% of {rail:g} V "
                        f"({limit:.3g} V). Feed the macro from more stripes",
                        SCRIPT, net=net, drop_v=drop, limit_v=limit))
            else:
                # check_harden's signoff_metric_missing already fails the
                # gate on the missing number
                r["ir_v"] = "not judged: metrics.json has no ir__drop__worst"
    return facts, violations


def check_harden_gates() -> Path:
    import check_harden
    return check_harden.GATES_YAML


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workspace", required=True, help="msde block workspace")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)

    ws = Path(args.workspace)
    try:
        top, spec = assemble(ws)
    except layoutlib.LayoutError as exc:
        raise CheckError(str(exc)) from exc
    macros = [{k: m[k] for k in ("cell", "instance", "location", "size_um",
                                 "pins", "ua", "dont_touch_pins",
                                 "clock_pins") if k in m}
              for m in spec["macros"]]
    too_big = [m for m in macros if m["location"] is None]
    tiles = ttlib.spec_tiles(spec)
    if too_big:
        violations = [checklib.violation(
            "top_harden", "error", None, m["cell"], "macro_too_large", [],
            f"the analog macro {m['cell']} is {m['size_um'][0]} x "
            f"{m['size_um'][1]} um, larger than the tile "
            f"({tiles}: {ttlib.tile_die_area(tiles)})", SCRIPT)
            for m in too_big]
        payload = checklib.report(SCRIPT, ws / "digital" / "rtl", violations,
                                  macros=macros)
        return payload, args.out
    if spec.get("ua_problems"):
        violations = [checklib.violation(
            "top_harden", "error", None, "ua_pins", "ua_pin_off_template", [],
            f"interface.yaml ua_pins do not fit the analog tile: {p}", SCRIPT)
            for p in spec["ua_problems"]]
        payload = checklib.report(SCRIPT, ws / "digital" / "rtl", violations,
                                  macros=macros)
        return payload, args.out
    if spec.get("row_blocked"):
        halo = spec["row_blocked"]["halo"]
        violations = [checklib.violation(
            "top_harden", "error", None, m["cell"], "macro_leaves_no_row", [],
            f"the analog macro {m['cell']} is {m['size_um'][1]:g} um high: "
            f"with its {halo:g} um PDN halo it leaves no full-width "
            "std-cell row below or above it at any y on the row grid in "
            f"the tile ({tiles}: {ttlib.tile_die_area(tiles)}). The rows' "
            "Metal1 rails are the tile's only horizontal power, so its "
            "grid would not be joined across the macro (PSM-0069); make "
            "the macro lower or use a taller tile", SCRIPT)
            for m in macros]
        payload = checklib.report(SCRIPT, ws / "digital" / "rtl", violations,
                                  macros=macros)
        return payload, args.out
    if spec.get("macro_lib_problems"):
        violations = [checklib.violation(
            "top_harden", "error", "macro_lib", macros[0]["cell"], p["kind"],
            [], p["msg"], SCRIPT) for p in spec["macro_lib_problems"]]
        payload = checklib.report(SCRIPT, ws / "digital" / "rtl", violations,
                                  macros=macros)
        return payload, args.out
    if spec.get("macro_clock_problems"):
        violations = [checklib.violation(
            "top_harden", "error", "top/harden/constraints.sdc", p.get("pin"),
            p["kind"], [p["corner"]] if p.get("corner") else [], p["msg"], SCRIPT)
            for p in spec["macro_clock_problems"]]
        payload = checklib.report(SCRIPT, ws / "digital" / "rtl", violations,
                                  macros=macros)
        return payload, args.out
    unpowered = [(m, pin) for m in spec["macros"]
                 for pin in unpowered_supplies(m)]
    if unpowered:
        violations = [checklib.violation(
            "top_harden", "error", None, m["cell"], "macro_power_unreachable",
            [], f"the analog macro {m['cell']}'s supply pin {pin} has no "
            f"{MACRO_POWER_LAYER} shape, and the tile's power stripes "
            f"(Metal4) join a macro only on {MACRO_POWER_LAYER}; draw {pin} "
            f"as a {MACRO_POWER_LAYER} strap across the cell's width, as "
            "corpus/msde/dac_tile's generator does", SCRIPT)
            for m, pin in unpowered]
        payload = checklib.report(SCRIPT, ws / "digital" / "rtl", violations,
                                  macros=macros)
        return payload, args.out
    unreached = [m for m in spec["macros"] if spec.get("power_unreached")]
    if unreached:
        pdn = spec["power_unreached"]
        col = pdn["width"] + 2 * (pdn["halo"] + STRIPE_SPACING_UM)
        violations = [checklib.violation(
            "top_harden", "error", None, m["cell"], "macro_power_unreachable",
            [], f"no place for the analog macro {m['cell']} in the tile lets "
            f"the tile's Metal4 power stripes reach both {m['power']['vdd']} "
            f"and {m['power']['vss']}: the PDN cuts a stripe at each of the "
            f"cell's own Metal4 (all of it OBS) grown by the "
            f"{pdn['halo']:g} um PDN halo and {STRIPE_SPACING_UM} um "
            "spacing, so a stripe joins a supply only through a column "
            f"{col:g} um wide with no Metal4, from the cell's top or bottom "
            "edge to one "
            f"of that supply's {MACRO_POWER_LAYER} straps; leave one for "
            f"{m['power']['vdd']} and one for {m['power']['vss']} "
            f"{pdn['step']:g} um to its right (the tile's VGND stripe beside "
            "its VPWR) - one Metal4-free column "
            f"{col + pdn['step']:g} um wide crossing a strap of each always "
            "fits", SCRIPT)
            for m in unreached]
        payload = checklib.report(SCRIPT, ws / "digital" / "rtl", violations,
                                  macros=macros)
        return payload, args.out
    import check_harden
    if any(m.get("dont_touch_pins") or m.get("clock_pins")
           for m in spec["macros"]):
        probe, _out = check_harden.run(["--workspace", str(top), "--to",
                                        PROBE_STEP, "--run-tag", PROBE_TAG])
        if probe.get("violations"):
            payload = checklib.report(SCRIPT, ws / "digital" / "rtl",
                                      probe["violations"], macros=macros)
            return payload, args.out
        synth = sorted(Path(probe["run_dir"]).glob("*-yosys-synthesis/*.nl.v"))
        if not synth:
            raise CheckError(f"the synthesis probe wrote no netlist under "
                             f"{probe['run_dir']}")
        probed = synth[0].read_text(encoding="utf-8", errors="replace")
        resolved, violations = resolve_dont_touch(probed, spec["macros"])
        clock_nets, clock_violations = resolve_clock_nets(probed, spec["macros"])
        violations += clock_violations
        if violations:
            payload = checklib.report(SCRIPT, ws / "digital" / "rtl",
                                      violations, macros=macros)
            return payload, args.out
        for m in spec["macros"]:
            if m["instance"] in resolved:
                m["dont_touch_nets"] = resolved[m["instance"]]
            if m["instance"] in clock_nets:
                m["clock_nets"] = clock_nets[m["instance"]]
        write_top_spec(top, spec)
    loads = macro_supply_ma(ws, spec)
    # compared with the recorded top_harden, not the digital block's harden
    # (#340): gate.py replaces gate-top_harden.json only after this returns
    inner, _out = check_harden.run([
        "--workspace", str(top), "--baseline",
        str((ws / "reports" / "recorded" / "gate-top_harden.json").resolve())])
    facts = {k: inner[k] for k in ("top", "run_tag", "resumed", "wall_s",
                                   "signoff_metrics", "connectivity",
                                   "run_dir", "metrics", "qor", "qor_diff")
             if k in inner}
    dont_touch = {f"{m['instance']}/{pin}": net for m in spec["macros"]
                  for pin, net in (m.get("dont_touch_nets") or {}).items()}
    if dont_touch:
        facts["dont_touch_nets"] = dont_touch
    lef = (top / "harden" / "runs" / check_harden.RUN_TAG / "final" / "lef"
           / f"{ttlib.wrapper_name(spec)}.lef")
    if lef.is_file():
        moved = trim_power_pins(lef)
        if moved:
            facts["power_ports_to_obs"] = moved
    violations = list(inner.get("violations", []))
    # even on a failed flow: a net the resizer missed is why it failed
    violations += dont_touch_unset(Path(inner.get("run_dir", "")),
                                   spec["macros"])
    clock_proof, clock_violations = macro_clock_proof(
        Path(inner.get("run_dir", "")), spec["macros"])
    violations += clock_violations
    if clock_proof:
        facts["clock_proof"] = clock_proof
    # max slew and max cap per corner, judged like the signoff metrics only
    # when the flow finished (check_harden recorded its table)
    metrics_path = Path(inner.get("run_dir", "")) / "final" / "metrics.json"
    if inner.get("signoff_metrics") is not None and metrics_path.is_file():
        drv_table, drv_violations = check_harden.corner_drv_metrics(
            json.loads(metrics_path.read_text(encoding="utf-8")),
            speclib.harden_signoff(spec) or {}, metrics_path.parent.parent,
            inner.get("top", ttlib.wrapper_name(spec)),
            analog_pads=analog_pad_pins(macros))
        facts["drv_metrics"] = drv_table
        violations += drv_violations
        odb = metrics_path.parent / "odb" / f"{ttlib.wrapper_name(spec)}.odb"
        feed, feed_violations = feed_check(
            odb, top / "harden" / "feed", spec, loads,
            json.loads(metrics_path.read_text(encoding="utf-8")))
        facts["power_feed"] = feed
        violations += feed_violations
    final_nl = (top / "harden" / "runs" / check_harden.RUN_TAG / "final" / "nl"
                / f"{ttlib.wrapper_name(spec)}.nl.v")
    if final_nl.is_file():
        iface = yamlio.safe_load((ws / "interface.yaml").read_text(encoding="utf-8"))
        want = {str(sig["name"]).lower() for sig in iface.get("signals") or []}
        want |= {str(k).lower() for k in iface.get("ua_pins") or {}}
        text = final_nl.read_text(encoding="utf-8", errors="replace")
        for m in spec["macros"]:
            violations += [checklib.violation(
                "top_harden", "error", None, m["cell"], "macro_pin_dropped",
                [pin], f"{m['instance']}.{pin} is not connected in the final "
                "netlist: the flow dropped it (STA-0201 in its log means the "
                "macro's liberty doesn't name the port), so it reaches no pad "
                "or cell, and top_lvs won't see that", SCRIPT)
                for pin in macro_pins_dropped(text, m["cell"], m["instance"], want)]
    payload = checklib.report(SCRIPT, ws / "digital" / "rtl",
                              violations, macros=macros,
                              **facts)
    return payload, args.out


def macro_pins_dropped(netlist: str, cell: str, instance: str, want) -> list[str]:
    """Which of `want` the final netlist's macro instance doesn't connect. OpenROAD
    drops a port it can't link and top_lvs then compares two netlists that both
    lack it, so nothing else here says so."""
    m = re.search(r"(?m)^\s*%s\s+%s\s*\((.*?)\);" % (re.escape(cell),
                                                     re.escape(instance)),
                  netlist, re.S)
    if not m:
        return sorted(want)
    wired = {name.lower() for name, net in
             re.findall(r"\.([\w\\\[\]]+)\s*\(\s*([^()]*?)\s*\)", m.group(1))
             if net}
    return sorted(p for p in want if p.lower() not in wired)


def main(argv=None) -> int:
    return checklib.cli_wrap(SCRIPT, lambda: run(argv), argv)


if __name__ == "__main__":
    raise SystemExit(main())
