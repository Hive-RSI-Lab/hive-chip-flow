# model_check_no_result (cosim)

A run of the model comparison gave no number for a declared measure, or ngspice
reported an error, was killed or ran out of time. The finding names the run: `model`,
`cell`, or the model with one port cut off.

**Cheapest fix first:** open the deck the finding names, under
`log/model_check/`, and its log beside it. When the cell's run fails and the
model's passes, the usual cause is a missing `.lib` or `.include` for the
cell's devices. A measure must be echoed as `name = value` on both runs. A slow
bench can carry its own `* sim_timeout_s:` line. A run with a port cut off
needs one number that survives the cut, or it looks the same as a run that
died: echo a level beside a crossing time.

**Trap:** never drop the measure from `tolerance` because its run gave nothing.
A comparison that did not run is not a pass.
