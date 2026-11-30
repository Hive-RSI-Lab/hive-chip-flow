# slew_or_cap_or_fanout_violation (timing)

OpenSTA flagged a net over its slew, capacitance or fanout limit - a
signal-integrity/drive-strength concern LibreLane's own sizing/buffering
did not resolve. Routes to `harden`.

**Cheapest fix first:** re-run harden; this class often self-resolves
across LibreLane's own buffer-insertion passes on a rerun. If it
persists, the finding names the net and corner - a `must_keep` cell or an
unusually high-fanout net in the RTL (a shared reset/enable driving many
loads) is the usual real cause.

**Trap:** do not chase this purely inside harden/config.override.json - a genuinely
high-fanout net is often an RTL structuring problem (split the driver
across a buffer tree in the design, not just at the physical layer).

## The one pin is a clock buffer (`clkbuf_0_*/Z`, the clock tree root)

On a small tile (a 1x1 Tiny Tapeout GF180 tile with about 150 flops was
seen) `timing` can fail at every corner on a single pin: the clock tree's
root buffer, with a max fanout over the limit (16 against 10) and a max
capacitance over it (0.242 against 0.2 pF). Setup and hold are fine.
TritonCTS built the H-tree down to its fourth level but, the die being
small, placed no buffers on levels 1 to 3, so the root drives all 16
level-4 buffers directly. `repair_design` never touches clock nets, so
re-running harden does not change it, and nothing in the RTL is the cause.

What did not help: `CTS_SINK_CLUSTERING_SIZE` and
`CTS_SINK_CLUSTERING_MAX_DIAMETER` (the same tree came back).

Fix: in `harden/config.override.json` set `CTS_DISTANCE_BETWEEN_BUFFERS`
(microns) low enough that buffers go in on the inner levels; 40 gave 63
clock buffers, 6 per path, and no fanout or capacitance violation on that
tile. A smaller block (37 flops) never hit it. Then re-harden
(`fix-timing` with `harden_config_edit`). The first harden after you add or
change the override may be recorded stale, because `config.json` is
regenerated while the gate runs; run harden once more and it records clean.

## A few long single-load nets over the slew limit at the max_ss corner only

The flow's post-global-route repair estimates wire parasitics with one RC
for every corner, so at the max-RC corners it runs low: on a riscv core
two single-load nets were estimated at 1.7 ns and signed off at 3.1-3.2 ns
at `max_ss_125C_3v00` (extracted cap about 1.4x the estimate). Repair saw
nothing to fix. A 40-45% `GRT_DESIGN_REPAIR_MAX_SLEW_PCT` hung
`repair_design`, and a 150 um repair wire length added about 1000 buffers
for one of the two nets.

Fix: in `harden/config.override.json` set
`"LAYERS_RC_SCALE": {"max_*": {"res": 1.1, "cap": 1.2}}`. The engine
multiplies the PDK's own wire RC for the matching corners (`LAYERS_RC`
itself stays the engine's); factors must be 1.0 to 3.0, so the scale can
only make repair more pessimistic. Start small and raise it a step at a
time, rerunning timing each step: more cap means more repair buffers. On
riscv, cap 1.4 cleared the slew but cost 9 ns of setup slack and failed
the Miller-2 crosstalk bound, cap 1.3 left two other nets over the limit,
and cap 1.2 passed everything. The effect is not monotone, so a passing
factor is a measured one, not a bound.
