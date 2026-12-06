# must_keep_removed_after_harden (top_harden)

A `must_keep` name in the spec (a hand-placed delay cell, a prescaler
flop, an output buffer) is not in the assembled top's final netlist:
place and route removed it or renamed it (a `rebuffer12` in its place).
`top_harden` passes on `check_harden`'s finding.

**Cheapest fix first:** the cell belongs to the digital side, so fix it
there, through `digital/`'s own router: add it to that harden config's
`RSZ_DONT_TOUCH_RX` as a hierarchical name, keep `(* keep *)` on it in
RTL, re-release that side, then re-run `top_harden`.

**Trap:** do not drop the name from `must_keep` to get past this. A cell
the flow rebuffered no longer has the delay or drive the spec chose.
