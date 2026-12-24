# macro_feed_over (top_harden)

The tile's power grid carries the analog macro's supply current badly.
`top_harden` takes the current each supply pin draws from the analog side's
em_ir bench at its worst corner. It loads that current on the macro's pin shapes
in the final layout's VPWR and VGND grids and solves the grid as resistors. The
current comes in from the full-height Metal4 power ports. Two things are judged:

- a wire or via carrying more than its `em_limits.yaml` limit. The message names
  the layer, where it is, its current and the limit;
- the drop at the macro plus the flow's own `ir__drop__worst` being over the IR
  budget, which is 5% of the rail unless `harden_signoff.ir_budget_pct` says
  otherwise.

The flow's own IR report doesn't place the macro's current, so it can't see this.
The usual cause is a macro whose supply reaches the tile's stripes through only one
column. Then all of its current runs down one Metal4 stripe and through the via
array where they meet.

**Cheapest fix first:** let more stripes join each supply. In
`analog/layout/gen_<block>.py`, run the vdd and vss Metal3 straps across the cell's
full width. Keep Metal4 off more than one column above each strap, so more of the
tile's stripes tie in and share the current (see `macro_power_unreachable`). A via
finding asks for taller straps: the grid puts as many cuts where a stripe crosses a
strap as the overlap holds. The tile's stripe pitch and width are the template's,
not the design's. Then run `analog/`'s layout gates and `top_harden` again. A bench that draws more
current than the block really does is also worth checking: the feed is judged at
the bench's worst corner.

**Trap:** don't raise `ir_budget_pct` or move the bench's current down to clear the
finding. The macro then runs on a supply that sags, or a stripe that wears out,
on silicon.
