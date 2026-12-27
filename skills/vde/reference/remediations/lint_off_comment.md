# lint_off_comment (lint)

The RTL, or a file it includes, tells a parser to keep quiet: a
`// verilator lint_off RULE` or `// slang lint_off NAME` comment, a `lint_off`
in a `` `verilator_config `` block, or a `` `pragma diagnostic `` with
`ignore=` or `warn=`. The warning never reaches the gate, so nobody has said
why it is safe, and the next one of that rule is hidden too. **Fix:** delete
the directive (and its `lint_on`) and run lint again. Read each warning that
appears: fix the RTL where it is a real defect, and give each of the rest its
own entry in `rtl/lint_allow.yaml` with the `file`, the `signal` (or `line`)
and a reason. An entry beside the comment doesn't help: the comment still
fails, and the entry then matches nothing.
