# survivor_connection_removed (bench_strength)

One terminal of a device was disconnected and no measure noticed. For a
MOSFET that is the bulk, or the drain when the bulk is tied to the device's
own source (floating that bulk would change nothing); the survivor's message
names which one. Routes to `testbench`.

**Cheapest fix first:** read the survivor's `deltas` in the gate's facts.
If a spec measure moved but stayed inside the spec, give its bound a
`sensitivity` in `tb/*.bounds.json`, max(3 sigma, 2%) of its mc spread
(2% when no sigma is known); a measure near zero (a low level, an off
current) takes `sensitivity_abs` with its `sensitivity_unit` instead,
sized from `abs_deltas` and no smaller than the deck's own resolution,
which the gate names when it refuses one. If nothing moved, a measure that only reads
a DC point may not see a floating bulk: fix the bench's `.measure` for a
spec measure the terminal actually drives, such as an output resistance.
A bench may not score a measure the spec doesn't declare, so a missing
one is a spec change: say so under OPEN.

**Trap:** some disconnections really are invisible at every port. If you
can show that, say so and escalate rather than bend a bound around it (the
same honesty rule as vde's equivalent mutants).

**Engine error:** when the fact says `killed_by_engine_error`, ngspice
failed on the mutant (its `engine_errors`) and printed nothing, so no
bound saw the fault. That is not a kill: make a bound fail on a measure
that still prints, or rule the mutant in `spec/mutant_rulings.yaml`.
