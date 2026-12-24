# pll_spo_not_post_layout (spec_lint)

The block is a PLL and its spec.yaml has `post_layout_bounds`, but none of
them holds the static phase offset between a `min` and a `max` at error
severity. Wire
resistance and capacitance move the charge pump's UP and DN pulses apart,
so an offset inside its limits on the schematic can leave them on the
extracted netlist, and pex_sim scores only what `post_layout_bounds` lists
(issue #537).

**Cheapest fix first:** add the measure, under the name the `measures` list
gives it, to `post_layout_bounds`:

    post_layout_bounds:
      spo_ps: {min: -20, max: 20}

and measure it in `layout_ref/<block>_pex_tb.cir`, with the same bounds in
its `.bounds.json`. The schematic bench in `pll_spo_unbounded.md` does not
carry over if the VCO runs while the charge is measured: through the wires
it moves more charge in and out of `vctrl` every period than the pump
leaves there. Compare the running charge averaged over one VCO period
before and after the pulses, both periods starting at a rising edge, and
take off the same difference from a run with no UP or DN pulses, scaled to
the same time between the two periods
(`blocks/pll/analog/layout_ref/pll_analog_pex_tb.cir` is one).

**Trap:** wider limits here than before layout hide the shift this check
is for. If the layout cannot meet them, that is a finding about the layout
or the pump, not about the limit.
