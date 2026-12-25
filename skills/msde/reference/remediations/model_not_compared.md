# model_not_compared (cosim)

The cosim bench simulates an ideal model of the analog block, the workspace
holds the cell it stands for, and nothing compares the two. Or the bench is
called `transistor` and its netlist does not instantiate the spec's `top` from
`analog/netlist/` or a wrapper around it, only a helper or a `.subckt` of its
own. A top that passes either way says nothing about the cell.

**Cheapest fix first:** write a small ngspice bench in `tb/` that instantiates
`model_check_dut` and measures what the top relies on (levels, a gain, a
settle time), and declare it as `model_check` in `tb/cosim_bench.json`.
`reference/recipes/cosim.md`, "The model comparison", lists the keys, and
`corpus/msde/dac_tile/tb/dac_tile_model_check.cir` is a bench to copy. A
`transistor` bench must reach the cell itself: instantiate it in the file
`analog_netlist` names. An extracted copy counts when it keeps the name of the
spec's `top`.

**Trap:** never move the cell out of `analog/netlist/` or set `analog_kind` to
`transistor` on a bench that still loads the model. Both hide the gap and leave
the model unproven.
