# tran_step_unconverged (pex_sim)

`pex_sim` ran the post-layout bench (`layout_ref/<block>_pex_tb.cir`) a
second time at its typical corner with the transient max step halved, and a
bounded measure crossed its bound between the two runs, moved by more than
0.5 % of its value, read zero in one run and not the other, or printed in
the first run only. A move under 0.5 % of the value's distance to the
bound's nearer side is solver noise and is not a finding unless it crosses
the bound: a few microvolts at 5 µV against a 0.3 V limit cannot change the
verdict. The other corners ran at the same step, so the move must also be
small at each of them: both the move itself and the same share of that
corner's value must stay under 0.5 % of its own distance to its bound. A
value close to a side, at this corner or another, keeps the move a finding.
The finding names the bench, the measure and the corner. Routes to
`testbench` (the bench-writer): the bench's step is what is wrong, not the
layout.

The halved step is half the first run's effective max step: the tran's
`tmax` when it has one, else ngspice's default, min(tstep, span/50). A
`.tran` line and a `tran` command inside `.control` are both halved; a step
given as `$name` is halved by a `let` put in before the command, so a bench
that loops over several steps halves each one. The report's
`step_halving` facts give the halved lines and both runs' values.

A measure that moves when the step is halved was read at a step too coarse
to trust: an oscillator's frequency read at 25 points per period, or a
crossing on a fast edge, can be several percent off and still inside its
bound.

**Fix:** give the bench's `tran` a finer max step (its fourth argument,
`tran tstep tstop 0 tmax`) until halving it moves no measure; for an
oscillator, a few hundred points per period is a common start. A long bench
may use a coarser step only where halving shows its measures do not move.

**Trap:** never widen the bound, drop the measure or shorten the bench to
get past the finding: the value it reads is only as good as its step.
