# model_port_unchecked (cosim)

The gate cut one port of the ideal model off and ran the comparison bench
again, and no declared measure moved by more than its tolerance. The bench
would not notice that port wrong in the model, or it does not run
`model_check_dut` on that node at all.

**Cheapest fix first:** drive or load that port in the `model_check` bench and
declare a measure that depends on it. An output needs a load it has to move;
an input has to change during the run. A model port called `gnd` is always
refused, because ngspice ties that name to node 0 everywhere: rename it.

**Trap:** `unchecked_ports` is for a port the model has no behaviour on, or one
this top never moves. Write that reason. "Hard to measure" is not one.
