# si_bound_violation (timing)

check_timing re-timed a corner with the SPEF's coupling caps kept, at
Miller factor 2 for setup (every aggressor switching against the victim)
and 0 for hold, and a worst slack went negative though the plain slack
did not. The finding names up to 20 startpoint -> endpoint paths. An
error by default (gates.yaml's timing row `si_bound`). Routes to `harden`.

**Cheapest fix first:** the bound is pessimistic (no timing windows), so
first look at how much it misses by. A small miss on a few nets: upsize the
victim's driver or add a buffer to cut the wire. A long parallel run:
space the victim from its aggressor or shield it (a routing blockage or a
wider pitch on that layer in the harden config). Re-harden and re-time.
An endpoint whose aggressor can never switch in the same cycle (a static
configuration pin, a slow test input) may go in spec.yaml
`timing.si_bound_waived: {endpoint: reason}` with the reason; an empty
reason is refused, and every other failing endpoint still fails.
