# must_keep_removed_after_harden (harden)

spec.yaml's `must_keep` names an instance or net (a hand-placed delay
cell, a prescaler flop, an output buffer) that synth kept but the final
netlist after place and route no longer carries: the resizer or a
repair step removed it, merged it, or gave it a new name such as
`rebuffer12`. A name inside the wrapper is found as `<instance>.<name>`
or `<instance>/<name>`, so this finding means it is really gone or
renamed. Routes to `harden`.

**Cheapest fix first:** add the instance and the nets it drives to the
harden config's `RSZ_DONT_TOUCH_RX` (as a hierarchical name), keep the
`(* keep *)` attribute on it in RTL, and harden again. Check
`final/nl/<top>.nl.v` for the name before you rerun signoff.

**Trap:** do not drop the name from `must_keep` to get past this. The
list is what the resizer and this gate both hold the layout to; a cell
the flow rebuffered no longer has the delay or drive the spec chose.
