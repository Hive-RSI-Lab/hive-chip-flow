# cdc_handshake_unsafe (cdc)

A bus crosses `qualified`: the destination loads it only when a synchronised
req (or mux enable) says it is ready. But the source flops that hold the bus
load with no wait on the destination: their enable (or the select of the mux
on their D path) reads no source-domain synchroniser of an ack from the
destination. So the source can load new data while the destination is still
sampling the old, and the destination can take a mix of the two. Routes to
`rtl`.

**Cheapest fix first:**
- Close the handshake: the destination returns an ack (a flop in its own
  domain, set when it has taken the data), the source synchronises it with
  two flops, and the data register loads only when that synchronised ack
  says the last transfer is done (`if (go && req == ack_sync) begin data <=
  d; req <= ~req; end`).
- Or hold the data some other way the netlist shows: load it from the same
  enable that toggles req, with that enable waiting on the synchronised ack.
- If the bus only ever changes one bit at a time, make it one gray-coded
  register and synchronise it bit by bit, so the multi-bit rule can prove it.

A waiver is the person's decision, never a fixer's.
