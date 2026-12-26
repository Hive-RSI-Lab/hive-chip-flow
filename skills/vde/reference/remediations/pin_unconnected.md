# pin_unconnected (harden)

An instance input pin in the final ODB is on no net at all, so nothing ever
drives it and the cell's output is undefined. The finding names each pin as
`instance/pin`. Power pins and antenna diodes are not counted, and no waiver
excuses it. Routes to `harden`.

**Cheapest fix first:** find the instance in the RTL, or in `final/nl` if the
name is a tool's, and look for a port left out of its connection list or left
empty (`.a()`). Connect the pin, or tie it to a constant if the design does not
use it, then re-harden. If the pin is connected in the RTL, a step of the flow
dropped it: compare the netlists of the steps to see which.
