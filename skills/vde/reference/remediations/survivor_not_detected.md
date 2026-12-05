# survivor_not_detected (mutate)

A mutant changed an output port in sim and still passed every visible
test: the bench drives the change out but checks nothing on that port.
The finding names the `port` and `t_ns`, the first time the mutant's
output differed from the original's, and the mutant's `class`. An error
whatever the class. Routes to `testbench`.

**Cheapest fix first:** add a check on the named port in the test that
runs at that time: compare it against a reference model or a known value
after the stimulus that moves it. Rerun `mutate`; the same mutant should
now be killed. If the mutant truly cannot change the block's behaviour,
prove it or rule it equivalent in `spec/mutant_rulings.yaml` with who
ruled and why; nothing else clears it.
