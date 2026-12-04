# bench_clock_faster_than_spec (sim, glsim)

The bench drives the primary clock with a shorter period than spec
`clock.period_ns` (1 ps of slack for rounding). The monitor times the
clock's rising edges, so it does not matter how the bench computes the
period. A run at a rate the spec never asked for, and timing never signed,
proves nothing about the block: in sim it passes at a speed no corner
closed, and in glsim the ss corner fails on the bench, not the design.
Routes to `testbench`.

**Cheapest fix first:** clock the bench at the spec period. Read it from
spec.yaml, or set the bench's period constant to `clock.period_ns`:

    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())   # period_ns: 20

Then fix any bench timeout written as a count of nanoseconds instead of
clock cycles.

**Never:** lower `clock.period_ns` to match the bench. A faster block is a
spec change, and timing has to close at the new period first.

**Replay:** `bin/eda python engine/scripts/check_sim.py --workspace <ws>`;
the report's `clock_monitor` names the clock and period it checked.
