# fsm_arcs_not_seen (cover, info)

Verilator found the state machine, but it extracted no transition out of
the named states, so fsm coverage says nothing about those states'
transitions. Line and branch coverage still see that code. It is info and
never fails the gate.

Verilator 5.052 reads a state's transitions only when its case item's
whole body is one state assignment:

- a plain `if (c) state <= A; else state <= B;`
- one `state <= c ? A : B;`
- a lone `state <= A;`

It reads nothing from an else-if chain, an `if` with no `else`, a nested
`case`, or a `begin ... end` that also assigns another register. So the
common style that updates `state` and the datapath in one always block is
blind; a machine written as a bare else-if chain with no `case` is not
seen as a state machine at all.

If you want fsm coverage to count the transitions, give `state` its own
always block with one choice per state as above, then make the tb take
each transition. Don't restyle a block only for the counter: the tb's
assertions on each transition check the same thing.

To silence the finding for a state whose transitions are checked another
way, exclude it in `rtl/cover_exclude.yaml` with the line the finding
names, `label` set to the bare state name, and a reason that says how:

```yaml
- file: top.v
  line: 6
  label: RUN
  reason: three-way exit; each arc has its own assertion in tb/test_run.py
```
