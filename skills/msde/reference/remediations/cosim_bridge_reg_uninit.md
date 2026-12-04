# cosim_bridge_reg_uninit (cosim)

A reg in the cosim bench top that the bridge writes (an a2d crossing, a
`DigitalPin(direction="output")` in the bench's `digital_pins`) has no start
value. It is X until the bridge's first write at the first sync point, and a
posedge read from it can be a false first edge that throws off any timing
measured from it. The gate reports this before the sim runs.

**Cheapest fix first:** give the reg a start value in the bench top, a
declaration initialiser (`output reg vout = 1'b0`, `reg vout = 1'b0;`) or an
`initial` assignment (`initial vout = 1'b0;`, or inside an existing
`initial begin ... end`). Pick the value the analog output really starts at.

**Trap:** do not add a reset. CosimBridge writes the reg on change as a
plain value, so nothing in the Verilog may drive it; a reset branch is a
second driver that the bridge's write and the always block fight over.
