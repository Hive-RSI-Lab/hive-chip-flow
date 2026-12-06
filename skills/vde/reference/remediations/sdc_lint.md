# sdc_lint (harden)

`harden/constraints.sdc` would not be read the way it was written. Before
LibreLane starts, check_harden reads `harden/flow.sdc` (LibreLane's base
SDC, then that file) in OpenSTA, on the TT wrapper synthesised by yosys,
and refuses it when read_sdc prints a Warning or Error (a `get_ports`,
`get_pins` or `get_nets` that matched nothing, a bad option), when a
`set_false_path`/`set_multicycle_path`/`set_max_delay`/`set_min_delay`
matches no timing path, or when the file sets a time unit other than ns.
Routes to `harden`. The netlist, the Tcl and the full log are in
`log/sdc_lint/`.

**Cheapest fix first:** open `log/sdc_lint/lint.log` and the finding's
line. Name objects as they appear in the flattened netlist
(`log/sdc_lint/tt_um_<top>.v`): the wrapper's ports (`ui_in[3]`,
`uo_out[0]`), and flattened instance and net names with dots
(`u_core.u_div.q`). For an exception that matches no path, check that its
`-from`/`-to` are the start and end points of a real path - a register's
clock pin or output, a port - and not a net in between (use `-through`
for that).

**Trap:** do not delete the exception or the constraint to make the
finding go away unless the path it named really is gone. Do not switch to
`-quiet` lookups: an object that matches nothing is still a dropped
constraint. Write every time in ns: after `set_cmd_units -time ps` every
number is read in ps, while the reports the flow reads back are in ns.
