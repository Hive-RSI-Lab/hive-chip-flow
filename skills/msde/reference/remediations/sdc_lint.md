# sdc_lint (top_harden)

The design SDC the assembled top carries (`{ws}/top/harden/constraints.sdc`:
the integrator's `{ws}/top.sdc` when there is one, else the digital side's
with each crossing port moved onto the macro's pin) would not be read the
way it was written.
`top_harden` passes on `check_harden`'s own finding: before LibreLane
starts, it reads the flow SDC in OpenSTA on the synthesised top and
refuses it when read_sdc prints a Warning or Error (a `get_ports`,
`get_pins` or `get_nets` that matched nothing), when a
`set_false_path`/`set_multicycle_path`/`set_max_delay`/`set_min_delay`
matches no timing path, or when the file sets a time unit other than ns.
The netlist, the Tcl and the full log are in `top/log/sdc_lint/`.

**Cheapest fix first:** open `top/log/sdc_lint/lint.log` at the finding's
line. With `{ws}/top.sdc`, fix that file and run `top_harden` again. Without it,
if the digital side alone passes `sdc_lint`, the object named changed when
the macro came in (a crossing port now on a macro pin): write `top.sdc`
with the names the flattened top netlist uses (`top/log/sdc_lint/`).
Otherwise fix the SDC in `digital/` through its own router, re-release
that side, then run `top_harden` again.

**Trap:** never edit `top/` - `top_harden` rebuilds it from the two sides
on every run. Do not delete the exception or switch to `-quiet` lookups to
make the finding go away: an object that matches nothing is still a
dropped constraint.
