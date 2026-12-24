# pex_field_reference_disagree (pex_sim)

A field solve of the drawn wires (FasterCap, on the 3D input klayout_pex
writes) and magic's extraction give the coupling C between two labelled nets
more than 20% of the smaller apart, or one of them has no C between the two.
The bench ran on magic's figure, so a measure that depends on this coupling
(kickback, crosstalk, a feedthrough zero) may be off by that much. It is a
warning: the gate's row still passes. Routes to review, not to the
layout-fixer: the layout is not what is wrong.

**Cheapest fix first:** the finding carries `magic_ff` and `field_ff`; the
report's `field_reference` has every pair compared (`terms`), the pairs that
were not and why (`not_compared`), and the solver's log
(`log/pex_sim/field/fastercap.log`).

- Decide whether the pair matters: put the solve's C in place of magic's on
  that pair in a copy of the extracted netlist and rerun the bench. A measure
  that stays well inside its bound needs nothing more than a note of both
  figures.
- If it matters, keep the bound and give the design the margin, or change
  what couples: more space between the two wires, a grounded wire between
  them, or a crossing at right angles in place of a parallel run.
- magic has none and the solve has plenty: magic dropped the pair. Check that
  both nets carry a label on a drawing layer (extresist loses an unlabelled
  net's coupling C), then the magic log.
- The two nets are a fet's gate and its source or drain (the message says so):
  the solve's figure includes the gate's side fringe to the diffusion, and
  the device model's overlap C may already hold part of it. Do not add the
  whole difference to the netlist.
- Two wires side by side with something over or under them, or very near
  each other, are where magic's per-length table is weakest. If a two-wire
  layout of your own shows the same gap, it is an extraction bug: fix it in
  the engine and add a test with a known answer.

**Trap:** no finding is not agreement when `field_reference.status` is
"unrun". The solve is only trusted on a layout up to 46 um long, the longest
one its meshes were compared with a finer one on (docs/pex.md), and only when
it finishes with no error in its log and with a matrix a layout could have. A pair in `not_compared` as one
the field solve "does not know well enough" is not agreement either. Never
raise `kpexlib.TOLERANCE`, `fieldref.MAX_LAYOUT_UM`, `MAX_MISMATCH`,
`MAX_PAIR_GAP`, `MAX_MESH_MOVE` or `MAX_SET_ASIDE` to clear a finding or an unrun.
