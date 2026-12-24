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

By default an enable on a flop does not help: the flow inserts no clock
gates, so the clock pin still toggles and the enable adds a mux. LibreLane's
`SYNTH_CLOCKGATE_MIN_WIDTH` would gate the clock of flops that share an
enable, but leave it unset for now: `lec` has no model for a clock-gate cell
and stops at `lec_unmodelled_cell`.

In a mixed-signal top the number is the digital side's alone. The analog
macro's liberty carries no power, so multiply its em_ir bench's supply
current by the supply voltage and subtract that from the whole chip's budget.

**Trap:** do not raise the budget to get a pass. It comes from what the supply
or the package can carry, so it changes only when that does.
