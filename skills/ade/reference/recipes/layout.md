# layout - generator code to a GDS that passes drc, lvs, erc, layout_match and pex_sim

Layout is code (docs/design.md 5). The layout-writer writes
`layout/gen_<block>.py`, `layout_gen.py` runs it, and klayout, netgen and
magic only judge the result. Nobody edits a GDS, ever: every gate rebuilds
it from the generator on each run, so a hand edit is overwritten and proves
nothing.

## Before the layout-writer starts

`sim_pvt` should be fresh-pass. LVS compares the layout against
`netlist/<block>.cir` at `sizing/sizing.yaml`'s values, so drawing a layout
for a netlist that is still moving wastes a layout pass. The pex bench
(`layout_ref/<block>_pex_tb.cir` and its `.bounds.json`) must exist too.
If it doesn't, spawn the bench-writer in PEX MODE first.

## What the generator must match

- Device sizes: the netlist's W/L and resistor lengths, after sizing.yaml's
  overrides. A generator constant that drifts from the netlist is the
  fault `lvs` is planted with.
- Pin labels: the netlist's subckt pin names, written in subckt order
  (magic numbers extracted ports in label order, and the pex bench binds
  them by position).
- Matched groups (spec.yaml `matching:`): place each row with
  `layoutlib.matched_row(top, unit_cell, {device: units}, pitch=...,
  pattern="ABBA" | "common_centroid" | "interdigitate", dummies=1)`. It
  returns each device's slots, the dummy slots and the pad boxes to wire.
  The dummies need netlist instances, with every terminal on the rail.
  `blocks/r2r_dac/analog` is the worked example.
- `layoutlib.finalize()` last, which snaps to the grid and flattens.

## The five gates, and who fixes what

| gate | reads | a failure goes to |
|---|---|---|
| drc | klayout GF180 signoff deck, per rule | layout-fixer (`analog_drc.md` remediation, by rule family) |
| lvs | netgen, layout vs netlist at its sizing | layout-fixer, unless the netlist is what is wrong |
| erc | CVC on the extraction: overvoltage per device rating, well and bulk ties, floating gates, forward-biased diodes; pin voltages from `supply.vdd` and `erc_nets` | layout-fixer (`analog_erc.md`); a pin range that is wrong is a spec fix |
| layout_match | the rows spec.yaml's `matching:` declares, read off the extraction: centroids, unit size, orientation, end dummies (netgen merges parallel units, so lvs passes a wrong pattern) | layout-fixer (`match_*.md`) |
| pex_sim | magic extraction with R and C, pex bench at each `pex_corners` corner, `pex_rc_knobs` knob and `pex_rc_corners` variant, and with `pex_fill` the shuttle's fill (DRC on the filled tile, bench with fill floating/grounded) | layout-fixer for `measure_out_of_bounds` and `fill_drc`, bench-writer for `measure_missing`, the spec's author for `pex_rc_knobs_without_corners` |

Declare `layout_code_edit` after every generator change, including each
fix, and re-run the gate that failed. Before pex_sim that is drc and lvs
too: it refuses a layout with no fresh pass of both. A pex bench change also needs a
declared `layout_code_edit`: `layout_ref/` is not one of `pex_sim`'s
hashed inputs, so only the mark stales it.

## Honest limits

`pex_sim` runs its corners on magic's extractor only. klayout_pex 2.5D only
checks magic's capacitance (each labelled net's total C and each probed
pair's coupling within 20%, else `pex_extractors_disagree`); it models no
N-well, so a net over a well is not compared, and its netlist is never
benched. A FasterCap field solve of the same GDS then checks each pair of
labelled nets, where a wrong coupling can hide in a net's total: past 20% is
the warning `pex_field_reference_disagree`, which does not fail the gate. It
covers layouts up to 46 um on their longest side (docs/pex.md); past that, or when the solve does not
finish or reports an error, the report's `field_reference.status` is "unrun" with the reason. A pair the solve does not know
well enough (its two entries apart, or moving between its two meshes) is listed in `not_compared`. A `pex_corners` corner does not move wire R and C (it moves the
devices, the passives, the temperature and the supply). `pex_rc_knobs: [c_high]`
or `all` in spec.yaml adds a run per knob with every R and C scaled by a pinned
factor, at the slow/hot corner for a `_high` knob and fast/cold for a `_low`
one. The factors (engine/reference/pex_rc_knobs.yaml) are an approximation, not
foundry RC corners, and each knob is one more ngspice run, so turn them on for
a block whose speed a wire limits. `pex_rc_corners: [hrhc]` or `all` runs the
PDK's real RC corners instead: one more extraction per magic variant, each at
its paired process (engine/reference/pex_rc_variants.yaml: hrhc with ss, lrlc
with ff, hrlc with sf, lrhc with fs). A path through many vias needs these,
since a variant moves a via by up to x3.33 and an `r_high` knob by x1.156. So a
knob that scales R runs only next to the variant at its process: `r_high` or
`rc_high` with hrhc, `r_low` or `rc_low` with lrlc
(`pex_rc_knobs_without_corners`).
That is four runs at most, not the sixteen of the full cross. `pex_fill: all`
adds the tile as the shuttle fills it: fill_all.rb on a copy, DRC with the
fill decks (`fill_drc`), and the bench at every scored corner with the fill
floating and grounded. The C a fill island adds lands on the nets next to it,
so a block with a sensitive high-impedance node turns it on. Absent a `pex_corners`, the corners are typical, slow/hot and
sim_pvt's worst per measure; a run that must see every corner says
`pex_corners: all`. An
`rm1` poly resistor extracts through a per-run patched copy of the PDK's
magic tech file (docs/spikes/glayout.md). If the PDK moves that line,
extraction refuses rather than calling the resistor a short.
