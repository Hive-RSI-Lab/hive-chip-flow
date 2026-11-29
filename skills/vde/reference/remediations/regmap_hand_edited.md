# regmap_hand_edited (lint, sim)

A file `engine/scripts/regmap.py` generated from the spec's
`regmap: rtl/<name>.rdl` (the register block `rtl/<name>.v` or its tests
`tb/regmap/test_<name>.py`) no longer matches the body hash in its own
header, or its hash lines are gone. Routes to `rtl`.

**Cheapest fix first:** put the change in the .rdl (offset, reset, access,
a new field) and run `eda python engine/scripts/regmap.py --workspace
<ws>`; it writes the block, the tests, the C header and
`reports/regmap.md` again, all from the same source.

**Trap:** rewriting the hash to match a hand edit passes this check and
then fails the generated register tests in sim (they hold the .rdl's
offsets and resets), so it only moves the failure. Logic the template
cannot express belongs in a hand-written module that instantiates the
generated block, not inside it.
