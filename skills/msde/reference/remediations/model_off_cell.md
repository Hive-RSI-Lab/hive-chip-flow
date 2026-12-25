# model_off_cell (cosim)

One declared measure differs between the ideal model and the cell by more than
its tolerance, on the same bench at tt. The finding gives both values and the
allowed difference.

**Cheapest fix first:** find out which of the two is right. When the cell
meets its spec, put the cell's measured value into the model and say in the
model's comment where it came from: a missing driver resistance, a load counted
twice and a stale constant are the common ones. When the cell is the wrong one,
fix it through the analog side's own gates. Then re-run `cosim`.

**Trap:** never widen the tolerance to the difference you just measured, and
never tune a second constant to hide the first. A model that agrees on one
measure by cancelling errors is wrong on the next.
