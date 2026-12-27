# fsm_arcs_not_seen (cover)

The state machine has a transition out of the named states that nothing can
count, so a 100% fsm count would say nothing about it. The gate fails until
the transition can be counted or the state is excluded with a reason.

The gate counts every constant assignment to the state register inside one
`case` on that register: `if`/`else if` chains, an `if` with no `else`, a
nested `case`, `?:`, and blocks that also assign other registers. It counts
both the one-block style (`state <= RUN;`) and the two-block style
(`state <= nxt;` with `nxt` chosen in a combinational block). A jump counts
only when the register itself made it, so one that a later assignment or a
reset replaced, or that another state of the same case item made, does not.
One reset still passes for the jump: one whose condition is a function call,
arithmetic, or a value the block itself computes, when it lands on the state
the jump asked for in that cycle.

It cannot count these:

- a next state that is computed (`state <= state + 1;`) or read from
  another register (`state <= return_state;`)
- an assignment to some bits of the register (`state[0] <= 1;`), or one made
  inside a task
- a machine with no `case` on its register (a bare `if (state == RUN)`
  chain), or with more than one
- a `casez` with `?` in its labels
- inside a generate block: a two-block machine, a case item that names two
  states, an assignment that a later one replaces, and a machine with an
  assignment after its `case`. Move it into a module of its own
- a branch between `// verilator coverage_off` and `coverage_on`

The gate says nothing at all, not even this finding, about a machine that
Verilator does not take for one and that has a form from this list, a bare
`if` chain for instance. It looks the same as a counter. If `fsm_total` in
the report is 0 for a block with a state machine, write it as one `case` with
constant next states.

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
