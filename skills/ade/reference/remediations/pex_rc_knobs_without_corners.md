# pex_rc_knobs_without_corners (spec_lint, pex_sim)

spec.yaml's `pex_rc_knobs` asks for a knob that scales resistance (`r_high`,
`rc_high`, `r_low`, `rc_low`, or `all`), and `pex_rc_corners` does not ask for
the PDK's RC corner at the same process. The knob moves every wire and via by
one factor, x1.156 at most. At hrhc a via goes from 4.5 ohm to 15, x3.33, so a
route through many vias passes `r_high` and fails the real corner. Nothing was
simulated. Routes to the spec's author.

**Fix:** add the variant the finding names to spec.yaml:

    pex_rc_corners: [hrhc]    # with r_high or rc_high
    pex_rc_corners: [lrlc]    # with r_low or rc_low
    pex_rc_corners: all       # all four; the sweep needs sf and fs

Each variant is one more extraction and one more ngspice run. `c_high` and
`c_low` scale C only and need no variant.

**Trap:** deleting `pex_rc_knobs` also clears this finding, and then no run
moves the wire resistance at all. Do that only when the spec's author agrees
wire resistance can't decide any of the block's bounds.
