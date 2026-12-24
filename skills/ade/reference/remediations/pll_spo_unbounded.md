# pll_spo_unbounded (spec_lint)

The block's `top` reads as a PLL (`pll` as a word of it), but spec.yaml
sets no limits on its static phase offset: the time between the reference
edge and the feedback edge once the loop has locked. A charge pump whose
UP and DN pulses carry different charge still locks, and its phase margin
is fine, so no other measure sees the offset (issue #537). In layout trims
of one pump it went past 100 ps, worst at the slow corners.

**Cheapest fix first:** add the measure with both limits, for every corner:

    - name: spo_ps
      bounds: {min: -20, max: 20}
      corners: all

with the same bounds in a bench's `.bounds.json`. `spo` and
`static_phase_offset` are both accepted, with or without a unit (`_s`,
`_ns`, `_ps`, `_deg`). Take the limits from the brief; if it gives none,
ask, and say in a comment where the number comes from.

A locked transient is the direct bench, and slow. The pump alone gives the
same number: hold `vctrl`, pulse UP and DN together for the PFD's reset
width and integrate the charge q0 into `vctrl`, then again with UP a known
dt longer for q1. The offset is `dt * q0 / (q1 - q0)`. Do it at both ends
and the middle of the `vctrl` range
(`blocks/pll/analog/tb/pll_analog_overlap_tb.cir` is one).

**Trap:** a `max` alone passes any offset of the other sign, and limits at
tt alone miss the corners where it fails. A block that is only a part of
the PLL (its bias, a divider) says `feedback: false` instead; the pump
does not.
