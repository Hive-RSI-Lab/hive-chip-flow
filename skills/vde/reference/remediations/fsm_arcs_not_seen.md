# fsm_arcs_not_seen (cover)

The state machine has a transition out of the named states that nothing can
count, so a 100% fsm count would say nothing about it. The gate fails until
the transition can be counted or the state is excluded with a reason.

The gate counts every constant assignment to the state register inside one
`case` on that register: `if`/`else if` chains, an `if` with no `else`, a
nested `case`, `?:`, and blocks that also assign other registers. It counts
both the one-block style (`state <= RUN;`) and the two-block style
(`state <= nxt;` with `nxt` chosen in a combinational block).

It cannot count these:

- a next state that is computed (`state <= state + 1;`) or read from
  another register (`state <= return_state;`)
- an assignment to some bits of the register (`state[0] <= 1;`)
- a machine with no `case` on its register (a bare `if (state == RUN)`
  chain), or with more than one
- a two-block machine written inside a generate block: move it into a
  module of its own
- a branch between `// verilator coverage_off` and `coverage_on`

**Cheapest fix first:** write the next state as a constant in each branch
(`RUN: state <= DONE;`). Then the count sees it, and the tb must take it.

If the state must stay as it is, check its transitions in the tb and exclude
it in `rtl/cover_exclude.yaml`, with the line the finding names, `label` set
to the bare state name, and a reason that says how it is checked:

```yaml
- file: top.v
  line: 6
  label: RUN
  reason: returns to a saved state; each return has its own assertion in tb/test_run.py
```
