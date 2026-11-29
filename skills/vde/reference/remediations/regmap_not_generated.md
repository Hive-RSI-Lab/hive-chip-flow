# regmap_not_generated (lint, sim)

spec.yaml names `regmap: rtl/<name>.rdl`, but there is no register block
under `rtl/` (lint) or no tests under `tb/regmap/` (sim) carrying a
`chip-flow regmap:` header for that .rdl. Routes to `rtl`.

**Fix:** run `eda python engine/scripts/regmap.py --workspace <ws>`. If
the generated files exist but were renamed or their first line rewritten,
delete them and generate again rather than restoring the header by hand.
