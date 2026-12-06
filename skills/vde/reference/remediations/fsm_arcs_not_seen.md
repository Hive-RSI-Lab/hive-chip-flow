# fsm_arcs_not_seen (cover)

Verilator found the state machine, but it extracted no transition out of
the named states. Verilator 5.052 reads a transition only from a plain
`if/else` or a single `?:` inside each case item. An else-if chain, a nested
`case` or a nested `?:` is not counted, so fsm coverage says nothing about
those states' transitions. Line coverage still sees that code.

Severity depends on how much of the machine is blind:

- At most half of its states (not counting `ANY`): info, never a failure.
- More than half: an error, and each blind state counts as one uncovered
  transition (`top.state::RUN->?`), so fsm coverage falls below `fsm_min`
  too. A machine whose transitions are mostly invisible would otherwise
  read 100%.

To fix it, write each named state's next-state logic as one `if/else` or
one `?:` inside its case item. The tb then has to take each transition
Verilator now counts. This is an RTL change, so do it as the block's own
style, not just to please the counter.

If a state really can't be written that way, exclude it in
`rtl/cover_exclude.yaml` with the line the finding names, `label` set to
the bare state name and a reason saying how its transitions are checked
instead (assertions, a directed test):

```yaml
- file: top.v
  line: 6
  label: RUN
  reason: three-way exit; each arc has its own assertion in tb/test_run.py
```

An excluded state no longer counts as blind. Excluding states only to get
under half is a waiver in all but name: it needs a reason that holds.
