# precheck_drift_unrecorded (release)

A tile ships only with a fresh precheck drift verdict (#512):
`reports/precheck_drift.json`, as `engine/scripts/precheck_drift.py --out`
writes it, must have status `pass`, be for the tt-support-tools commit
`engine/reference/tt/VENDORED.md` pins now, and be at most
`--max-drift-age-d` days old (7 by default). The message says which of
these failed: missing, another pin, too old, or not a pass (with the
report's finding kinds). A pass is copied into `release/manifest.json`'s
versions and the attested `tt_submission`.

**Cheapest fix first:** run
`bin/eda python engine/scripts/precheck_drift.py --out <workspace>/reports/precheck_drift.json`
and release again. It reads GitHub's API only and runs no EDA tool.

**Trap:** a report that is not a pass is upstream's precheck moving away
from the vendored one; clear it as
`skills/vde/reference/remediations/precheck_drift_gf180.md` says (read the
diff, bump the pin), never by copying an older passing report, editing its
fields or widening `--max-drift-age-d` to take a stale one.
