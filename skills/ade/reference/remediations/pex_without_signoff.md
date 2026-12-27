# pex_without_signoff (pex_sim)

`pex_sim` did not extract the layout, because `drc` or `lvs` has no fresh pass
on it. A layout with an open gate or a short still extracts and still
simulates, so its numbers say nothing about the block. The finding names each
gate and what is wrong with its record in state.json: no recorded result, a
recorded fail or refusal, or a pass on inputs that have changed since (the
generator, the GDS, the netlist or the sizing). The report's `signoff` lists
both gates. Routes to `review`.

**Fix:** run `drc`, then `lvs`, on this workspace through `gate.py`, fix what
they find in the generator, and run `pex_sim` again. If a gate reads stale
right after it passed, look at the changed input the finding names.

A waiver in `reports/waivers.json` counts in place of a pass on the terms
release uses. One that no longer holds is named in the finding.

**Trap:** `--no-signoff` is for a harness that scores this gate alone on a
scratch copy. Never use it to get a number for a layout you will keep:
`gate.py` does not pass it, and `state.py record-gate` refuses such a result.
