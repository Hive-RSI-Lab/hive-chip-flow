# lint_off_comment (lint)

A file under rtl/, or one it includes, tells a parser to keep quiet, so the
warning never reaches the gate. Nobody has said why it is safe, and the next
one of that rule may be hidden too. The finding names the directive:

- `// verilator lint_off RULE` or `// slang lint_off NAME`, a
  `` `verilator_config `` block, or a `` `pragma diagnostic `` with `ignore=`,
  `warn=` or a macro in it. **Fix:** delete it (and its `lint_on`) and run
  lint again. Read each warning that appears: fix the RTL where it is a real
  defect, and give each of the rest its own entry in `rtl/lint_allow.yaml`
  with the `file`, the `signal` (or `line`) and a reason.
- `// synopsys full_case`: simulation keeps the old value or x for a missing
  case, and synthesis builds something else. **Fix:** delete it and write the
  `default:` branch.
- `/*verilator public*/` on a signal hides that nobody reads it. **Fix:**
  delete it, then use the signal, remove it, or list it as above. A testbench
  that needs to see inside takes verilator's `--public-flat-rw` option.

An entry beside the directive doesn't help: the directive still fails, and the
entry then matches nothing.
