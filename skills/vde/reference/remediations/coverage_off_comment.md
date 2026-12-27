# coverage_off_comment (cover)

A file under rtl/, or one it includes, has a comment that takes lines and
toggles out of the coverage count: `// verilator coverage_off`,
`/*verilator coverage_block_off*/`, or a `` `verilator_config `` block. The
percentage then covers only what is left, and nobody has said why the hidden
lines need no test.

**Fix:** delete the comment (and its `coverage_on`) and run cover again. For
each line or toggle that is now missed, add a test that reaches it. If no test
can, name that one line in `rtl/cover_exclude.yaml` with a reason:

```yaml
- file: top.v
  line: 42
  reason: default branch; all four states are used, so nothing reaches it
```

An entry for the comment itself doesn't help: the comment still fails.
