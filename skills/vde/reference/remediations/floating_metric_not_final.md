# floating_metric_not_final (harden, warning)

The `timing__drv__floating__nets` metric gets its net names from the log of an
earlier step (global placement), not from the final design. The final ODB
disagrees with that log. Either a signal net the log calls floating is driven
in the final ODB, or a net the final ODB leaves undriven is missing from the
log. The finding names the step and each net (`driven_in_final`,
`missing_from_metric`). Routes to `harden`.

**What to do:** trust the final ODB. A net it leaves undriven is already a
`net_undriven` error; fix that first. A net the log names but the final ODB
drives was mended by a later step (a repair or a tie cell): check in
`final/nl` that the driver is what the RTL means, not a tool's tie-off.

**Trap:** do not add a `floating_nets_waived` entry to quiet the metric. It
excuses no undriven net, and a waiver for a net the final design drives is
stale from the day it is written.
