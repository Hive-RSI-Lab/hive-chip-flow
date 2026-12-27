# lint_broad_waiver (lint)

An entry in `rtl/lint_allow.yaml` is too broad: it has no `file`, or it has
neither a `signal` nor a `line`, or its `signal` is quoted text that is no
name (the `=` in every BLKSEQ message, a type). It would also hide the next
warning of that rule, which nobody has read. **Fix:** replace it with one
entry per warning lint prints now, each with the `file` (e.g. `rtl/top.v`),
the `signal` the warning names (or its `line` when it names none) and its own
reason. Read each warning first: fix the RTL where it is a real defect, and
waive only the rest.
