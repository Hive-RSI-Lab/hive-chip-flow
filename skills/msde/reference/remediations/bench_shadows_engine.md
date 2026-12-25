# bench_shadows_engine (cosim)

A Python file in `tb/` has the name of one of chip-flow's own modules in
`engine/lib` or `engine/scripts` (`tb/cosim_corners.py`, `tb/corners.py`).
Both folders are on the import path and both files are imported by that bare
name, so the one that loads first is used for both. The bench then runs on the
engine's code or the engine on the bench's, and every corner can die on a
missing attribute. The gate reports this before the sim runs.

**Cheapest fix first:** rename the bench's file to something of the block's
own (`tb/pll_corners.py`) and change the bench's `import` lines to match.

**Trap:** do not keep the name and load the file by path or reorder
`sys.path`. The next bench that imports it by name has the clash again.
