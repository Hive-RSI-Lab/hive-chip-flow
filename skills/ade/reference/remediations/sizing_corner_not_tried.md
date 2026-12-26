# sizing_corner_not_tried (drc)

A warning. `drc` draws the block at the min and max of every size in
`sizing/sizing.yaml`, and at the values this finding lists the drawing did not
change, or a size tied by `ratio_of` had no value to take. Nobody knows yet
whether the generator can draw them. Routes to `layout` (the layout-fixer).

**Fix:** when the drawing did not change, make the generator use the size.
It either reads it from `sizing/sizing.yaml`, or types it as a constant at
module level named after the size in capitals (`C1_W` for `c1_w`) that holds
the size's present value. A constant with another name, or one that is worked
out from others, is not found. When the generator holds the size down to a
smaller value, narrow the bound in `sizing/sizing.yaml` to that value; the
analog-designer owns that file. When a tied size had no value to take, widen
its bounds or narrow the base size's.

**Trap:** a size the layout has no use for (a bias current, a bench value) is
listed here too. Leave the warning; do not add a constant nothing reads.
