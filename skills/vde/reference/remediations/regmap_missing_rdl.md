# regmap_missing_rdl (lint, sim)

spec.yaml's `regmap:` names an .rdl file that is not in the workspace.
Routes to `rtl`.

**Fix:** correct the path in spec.yaml (it is workspace-relative, under
`rtl/`) or add the .rdl, then run `eda python engine/scripts/regmap.py
--workspace <ws>`. A block without registers drops the `regmap:` key.
