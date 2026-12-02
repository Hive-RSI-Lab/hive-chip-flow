# reset_less_to_reset_path (cdc, warning)

A flop with no async reset feeds, through logic, the D of a flop in the same
domain that has one, and nothing holds that load off while the reset is on. When
the reset releases, the reset flop loads whatever the reset-less flop powered up
holding, so its known reset value lasts one clock. A warning: the cdc gate counts
errors only. Routes to `rtl`.

**Fix:** reset the source flop too, or gate the destination's load with an
enable or mux select that an async-reset flop drives (a valid bit, a state
register), so the load waits until that flop says the data is good.
