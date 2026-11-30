# pex_devices_merged (pex_sim)

The magic extraction of the layout has fewer MIM caps (`cap_mim_*`
instances, counted through subcircuits and `m=`) than the reference
cell in `netlist/<block>.cir`. Two MIM top plates drawn touching or
overlapping extract as one cap, and the two caps' nets are shorted
through it, so the extraction is a different circuit and the gate runs
no bench on it. Routes to `layout` (the layout-fixer).

This usually shows only at some sizings: a generator that places each
cap at a fixed origin and grows it with its `*_w` parameter is clean at
the default size and merges two caps once their sizes add up past the
gap between them (the PLL's C1 and C2 at large `c1_w + c2_w`).

**Fix:** in `layout/gen_<block>.py`, place the caps so every pair of top
plates stays at least the MIMTM.6 spacing apart (0.6 um on GF180; leave
margin, e.g. 3 um, so the bottom plates also clear MIMTM.1) at every
size the sizing bounds allow: place them in order and push each one past
any already-placed cap whose x range it overlaps, then raise
`LayoutError` if a pair still ends up closer than the spacing (a sizing
that cannot fit is refused, never drawn). Check it at the largest sum of
cap sizes in bounds, not only at the default.

**Trap:** never answer this by changing `netlist/` (one cap instead of
two) or by widening a sizing bound - the layout follows the netlist.
LVS can also catch it (`cap_mim` count differs), but only at the sizing
it ran; the fix must hold over the whole bound range.
