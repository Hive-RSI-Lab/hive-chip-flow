# power_over_budget (harden)

The block's estimated total power is over spec.yaml's
`harden_signoff.power_budget_mw`. The finding's `value` is in watts and
`report` names where it was read: the last post-route STA step's `power.rpt`
at the corner that draws the most, or `metrics.json`. Nothing simulated the
activity: OpenSTA assumes a toggle rate for every net, so a block that is
mostly idle draws less than this and a busy one may draw more. Routes to
`harden`.

**Cheapest fix first:** open that `power.rpt` and see which group leads. A
large Clock group is flops clocked while they hold their value: give them an
enable, or slow the clock if the requirement allows it. A large Combinational
group is wide logic that toggles every cycle: hold its inputs still when the
result is not used. Re-harden and compare with `chip-flow qor diff`.

**Trap:** do not raise the budget to get a pass. It comes from what the supply
or the package can carry, so it changes only when that does.
