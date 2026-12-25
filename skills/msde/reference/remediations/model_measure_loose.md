# model_measure_loose (cosim)

A declared measure is allowed to differ by more than a fifth of the furthest it
moves when any port of the model is cut off. It agrees whatever the model does,
so it proves nothing. The finding gives the allowance and that move. Or the
measure is a time counted from t = 0: it holds the delay before the edge, and a
share of that can be longer than the edge itself.

**Cheapest fix first:** look at `of`. It must name a measure of the same unit
and about the same size: a settle time held to a share of a voltage allows
anything. The gate reads no units, so check that yourself, and check for a time
printed in microseconds. With no `of`, the allowance is a share of the
measure's own value. Time an edge from the input that starts it, with
`trig v(in) ... targ v(out) ...`, not with `when` or `trig at=0` alone.
When the move is 0 the measure does not depend on the model: probe
`model_check_dut`'s pins, not the source that drives them. An offset on a large
common level is better measured as a difference.

**Trap:** never drop the only measure that sees a behaviour the top relies on.
Measure it better.
