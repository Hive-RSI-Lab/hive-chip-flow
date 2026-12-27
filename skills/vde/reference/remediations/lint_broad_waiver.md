# lint_broad_waiver (lint)

An entry in `rtl/lint_allow.yaml` waives its rule over the whole design: it
has only a `rule`, or a `rule` and a `file` when `rtl/` holds just that file.
It would also hide the next warning of that rule, which nobody has read.
**Fix:** replace it with one entry per warning lint prints now, each with the
`file` (e.g. `rtl/top.v`), the `signal` the warning quotes (or its `line`)
and its own reason. Read each warning first: fix the RTL where it is a real
defect, and waive only the rest.
