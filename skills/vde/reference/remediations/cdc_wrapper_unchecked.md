# cdc_wrapper_unchecked (cdc, warning)

The tile ships through the generated TT wrapper with its pad reset
synchroniser, but the cdc gate checked the block alone: the wrapper
scope takes one clock domain, no waivers in spec/cdc.yaml, no macros,
and `ports` entries the wrapper's pins can carry, and the message names
which of those this tile breaks. rst_n was checked raw (async) at the
block, so the block's own findings still stand; what is not checked is
the wrapper's synchroniser and the path from it into the block. Routes
to `review`.

**Cheapest fix first:** nothing to change when the reasons are real (a
second clock domain is the usual one): read the block-alone findings as
the check of record, and confirm in review that each domain's reset
passes through a synchroniser of its own. If a reason is a leftover (a
waiver that no longer matches anything, a `ports` entry on a pin the
wrapper could carry plainly), remove it and the tile is analysed as it
ships.

**Trap:** do not set `pad_reset_sync: off` to silence this. That changes
the shipped wrapper, not the check.
