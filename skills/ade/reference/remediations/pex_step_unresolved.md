# pex_step_unresolved (pex_sim)

`pex_sim` reruns the post-layout bench (`layout_ref/<block>_pex_tb.cir`)
at half its transient max step to show its measures do not move with the
step (`tran_step_unconverged`), and it could not read one of the bench's
transient analyses well enough to halve it. The finding names the line.

It reads a `.tran` line and a `tran` command inside `.control`. Each
argument must be a number (`10p`, `2e-9`), a `$name` that every `set` of it
in the `.control` block gives a number, or a `$&vec` that a `let` in the
block defines. A `$name` nothing sets, a `set` to something that is not a
number, a `.param` brace expression, or a line that is not
`tran tstep tstop [tstart [tmax]]` is refused. Routes to `testbench`.

**Fix:** write the step as a number, or `set` the variable to a number in
the `.control` block before the `tran`.

**Trap:** never remove the transient analysis or hide it from the gate to
get past the finding: a bench nothing can rerun at a finer step proves
nothing about its step.
