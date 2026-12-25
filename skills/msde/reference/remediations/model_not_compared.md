# model_not_compared (cosim)

The cosim bench simulates an ideal model of the analog block, the workspace
holds the cell it stands for, and nothing compares the two. A top that passes
on such a model says nothing about the cell.

**Cheapest fix first:** write a small ngspice bench in `tb/` that instantiates
`model_check_dut` and measures what the top relies on (levels, a gain, a
settle time), and declare it as `model_check` in `tb/cosim_bench.json`.
`reference/recipes/cosim.md`, "The model comparison", lists the keys, and
`corpus/msde/dac_tile/tb/dac_tile_model_check.cir` is a bench to copy.

**Trap:** never move the cell out of `analog/netlist/` or set `analog_kind` to
`transistor` on a bench that still loads the model. Both hide the gap and leave
the model unproven.
