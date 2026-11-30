# macro_leaves_no_row (top_harden)

The analog macro is so high that, with the tile's PDN halo above and below
it, no y on the row grid leaves one full-width std-cell row in the tile,
so `top_harden` ran no harden. The rows' Metal1 rails are the tile's only
horizontal power: with every row cut, the grid on the macro's two sides is
not joined (PSM-0069). The finding gives the macro's height, the halo and
the tile's die area.

**Cheapest fix first:** the height comes from the analog layout -
`analog/layout/gen_<block>.py` decides it. Make the cell lower there
(wider placement, fewer or folded devices within what the sizing allows),
through `analog/`'s own router and its own layout gates to a fresh
release, then `top_harden` again. A taller tile is the other way, where
interface.yaml's `tiles` and the analog pin template have one.

**Trap:** don't shrink the PDN halo or edit the power grid check to get a
row. Never hand-edit the LEF under `top/macros/`; `top_harden` rewrites it
from the GDS on every run.
