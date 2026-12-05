# async_release_untimed (timing)

A flop's asynchronous reset (or set) pin has no constrained timing path in
any form, so OpenSTA never checks its release for recovery or removal. Only
an unconstrained path reaches it, usually from a reset input port with no
`set_input_delay`, or one under a `set_false_path`. A reset synchroniser
stage's own reset pin is exempt, since it is meant to release asynchronously,
and so are pins tied to a constant. The finding names the pin and, if one
matches, the `timing.unconstrained_ok` glob that does not cover it. Routes to
`rtl`.

**Cheapest fix first:** reset the flop from a reset synchroniser on its own
clock (assert async, release on the clock), as `rdc_unsynced_release`
shows. The synchroniser's output reaches the pin through a timed recovery
path. If the reset input really is synchronous to that clock, which spec/cdc.yaml
`ports` should then say, give it a `set_input_delay` in
`harden/constraints.sdc` so its release is timed like any other input.

**Trap:** do not add the pin to `timing.unconstrained_ok`. It has no effect
here, and a reset release nobody times is the reset race
`recovery_violation` exists to catch. A `set_false_path` on the reset is
what causes this finding, not a cure for it.
