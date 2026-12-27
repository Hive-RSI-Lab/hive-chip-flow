# fsm_not_followed (cover)

A register works as a state machine: its next value is one of several
constants, and which one depends on comparing the register with them. But it is
written in a form where the gate cannot list the transitions. The fsm count
leaves it out, so without this finding a transition no test takes would go
unnoticed. `line` is where the register is declared and `label` is its name.

The forms that end up here:

- an `if (state == IDLE) ... else if (state == RUN) ...` chain
- a one-hot `case (1'b1)` on the bits of the register, or
  `if (state[RUN]) next[DONE] = 1'b1;`
- a next state from a function or a task, in the module or in a package
- a next state built with `assign` and `?:`
- a `case ({state, go})` on the state and its inputs together
- a state in a field of a packed struct, a `case` on it included. `label` is
  then the register with the field's bits, such as `ctx[5:4]`, and each field
  gets its own finding

**Cheapest fix first:** keep the state in a register of its own, and write the
machine as one `case` on it with a constant next state in each branch:

```verilog
case (state)
  IDLE: if (go)   state <= RUN;
  RUN:  if (stop) state <= IDLE;
        else if (done) state <= DONE;
  default: state <= IDLE;
endcase
```

Then the gate counts every transition, and the tb must take each one. The two
block style (`state <= next;`, with `next` chosen in a `case (state)`) counts
too. `fsm_arcs_not_seen` lists what such a `case` may not contain.

If the register must stay as it is, or is no state machine, check its
transitions in the tb and exclude it in `rtl/cover_exclude.yaml` with the
`file`, `line` and `label` of the finding and a reason that says how it is
checked:

```yaml
- file: top.v
  line: 6
  label: state
  reason: one-hot for speed; tb/test_seq.py asserts each of the 7 transitions
```

Two things that few would call a state machine work like one and get named: an
error code that keeps the first error (`if (err == 0) err <= 2;`), and a
grant or priority level held until it is acknowledged.

**What the gate still does not name.** Check these in the tb yourself:

- a one-bit state register (its two flips are in the toggle count)
- a register whose next value is worked out in another module, or a state kept
  in an interface
- states kept in an array or in a field of an unpacked struct
- a next state read out of a generate block by name (`state <= c[0].next;`)
- a clocked block with blocking assignments that first copies the next state
  under a condition and then works out the one after it
  (`if (rst) s = 0; else s = n;` and then `n = ...` from `s`)
- a clocked block that copies the state, compares the copy with its values in an
  `if` chain and writes it back (`n = s; if (n == 0) n = 1; ... s <= n;`)
- a machine that steps with `state + 1` or `state.next()` and compares itself
  with only one or two constants: that is what a counter looks like
- a state told apart by single bits of a code that is not one-hot
  (`!s[1] && s[0]`), by `s < 2'd1` or by `~|s`
- a one-hot machine that moves its bit (`s[0] <= 0; s[1] <= 1;`), or whose next
  states are equations (`n[1] = s[0] & go | s[1] & ~stop;`), or that works out
  which bit to set (`n[go ? RUN : IDLE] = 1;`)
- a next state from a table or through a mask (`{2{idle}} & RUN | ...`)
- a register written together with others (`{state, out} <= ...;`)
