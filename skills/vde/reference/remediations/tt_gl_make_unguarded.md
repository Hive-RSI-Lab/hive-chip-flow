# tt_gl_make_unguarded

The staged `test/Makefile` stops any `make` run without `GATES=yes`, so the
gate-level test can only run on the shipped netlist. A run step of a workflow
in the submission tree calls `make` (a `make clean` included) without that
prefix, and the job dies on the guard on its first Actions run
(`engine/lib/ttship.py`, #551). The message names the workflow, the step and
the command.

Prefix the command `GATES=yes`, as the staged workflow does
(`GATES=yes make clean`, then `GATES=yes make`), or set `GATES: 'yes'` in the
step's `env:`, and re-run release. Never remove the guard from the Makefile.
