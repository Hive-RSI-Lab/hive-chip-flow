# yield_unscored (mc)

Some Monte Carlo samples hit the ngspice time limit twice, the second time
at 4x the limit, and measured nothing. Each counts as a miss, and those
misses alone hold the yield's lower bound under `mc.yield_min`: with the
samples that finished, the design proves it. `timed_out` on the finding and
on each group says how many.

**Cheapest fix first:** run `mc` again when the machine is quieter, or with
fewer runs at once: set `CHIP_FLOW_MC_JOBS` to a number, since the default,
`auto`, keeps a quarter of the cores going however busy the machine is. Every
finished sample is kept in `log/mc.samples.jsonl`, so only the timed-out ones
simulate. If the same seeds time out alone on an idle machine, raise the bench's own
`* sim_timeout_s: N` line, or find what makes ngspice stall on that draw.

**Trap:** a seed that always stalls may be a circuit that never settles.
Look at its deck in `log/mc/` before raising the limit again; never drop
the sample or lower `runs` or `yield_min`.
