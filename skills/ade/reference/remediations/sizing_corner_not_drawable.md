# sizing_corner_not_drawable (drc)

`sizing/sizing.yaml` allows a size the generator cannot draw. `drc` draws
the block at the min and max of every size, one at a time (every step of a
count such as `m` or `nf`). The finding names the size, the value, its
bounds and the generator's own error. The block's present sizes may be
clean: the next sizing loop can still pick this value, and the layout then
stops. Routes to `layout` (the layout-fixer).

**Fix:** read the generator's error. If the limit is a number typed for one
size (a unit count, a pitch, a row height), work it out from the size in
`layout/gen_<block>.py`. If the shape has no room at that value, narrow the
bound in `sizing/sizing.yaml` to a value that draws and say why in a comment;
the analog-designer owns that file. Try it with `layout_gen.py --workspace
<ws> --corners`, which makes the same draws without the DRC run.

**Trap:** never catch the error in the generator and draw another size
instead: the layout would no longer be the size it was asked for. Read
`sizing_corners.not_tried` in the report too. A size listed there was not
checked, most often because the generator's constant has another name.
