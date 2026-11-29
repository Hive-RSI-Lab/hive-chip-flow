# regmap_bad_path (spec_lint)

spec.yaml's `regmap:` is not a workspace-relative path to a `.rdl` file
under `rtl/` (it is absolute, uses `..`, has another suffix, or is not a
string). Routes to the spec writer.

**Fix:** `regmap: rtl/<name>.rdl`, then run `eda python
engine/scripts/regmap.py --workspace <ws>`.
