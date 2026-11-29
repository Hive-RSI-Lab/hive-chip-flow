# regmap_stale (lint, sim)

The spec's `regmap: rtl/<name>.rdl` changed after `engine/scripts/regmap.py`
generated the register block or its tests: the .rdl hash in their header is
the old one. Routes to `rtl`.

**Fix:** run `eda python engine/scripts/regmap.py --workspace <ws>` and
commit what it writes. Then update anything hand-written that uses the
block's ports (a renamed field renames its `<reg>_<field>` port).
