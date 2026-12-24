# power_over_budget (harden)

The block's estimated total power is over spec.yaml's
`harden_signoff.power_budget_mw`. The finding's `value` is in watts and
`report` names where it was read: the last post-route STA step's `power.rpt`
at the corner that draws the most, or `metrics.json`. Nothing simulated the
activity: OpenSTA assumes a toggle rate for every net, so a block that is
mostly idle draws less than this and a busy one may draw more. Routes to
`harden`.

**Cheapest fix first:** slow the clock if the requirement allows it: nearly
all of this number scales with it. Then open that `power.rpt` and see which
group leads. For Clock and Sequential, cut flops: narrower counters and
registers, no copies of the same state. For Combinational, share or narrow
the wide logic. Re-harden and compare with `chip-flow qor diff`.

An enable on a flop does not help here: the flow inserts no clock gates, so
the clock pin still toggles and the enable adds a mux.

In a mixed-signal top the number is the digital side's alone. The analog
macro's liberty carries no power, so add what its em_ir bench draws and set
the budget with that taken off.

**Trap:** do not raise the budget to get a pass. It comes from what the supply
or the package can carry, so it changes only when that does.
