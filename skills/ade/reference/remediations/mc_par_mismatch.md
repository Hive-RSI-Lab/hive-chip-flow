# mc_par_mismatch (mc)

In the deck Monte Carlo is about to run, a multiplied MOS, pnp or
resistor carries a `par` that is not its total multiplier: its own `m` times
the `m` of every instance above it. The PDK sizes a device's mismatch from
`par`, not `m`, so its sigma would come out wrong: too large when `par` is
short, too small (a yield that looks better than it is) when `par` is over.
Nothing was simulated. Routes to `netlist`.

**Cheapest fix first:** open the instance the finding names. If the netlist
writes `par` on it, delete that `par` and the gate writes the right one. If
the `par` sits on an instance of your own subckt (`XU a unit m=4 par=4`),
delete it there too: it never reaches the devices inside unless the subckt's
header declares `par` and they read it. If the finding says the `par` cannot
be shown equal, write `par` as the same expression as `m`. If the netlist
writes no `par` at all, the gate's own rewrite is at fault: file it against
the tool flow, with the instance and its subckt.

**Trap:** changing `m` to agree with a wrong `par` clears the finding and
changes the circuit. The multiplier is what the layout draws; `par` follows
it.

**What it does not see:** a file that the bench or the netlist includes is
not opened, so nothing in it or under it is compared; write the subckt in the
netlist or the bench itself. And ngspice lets an `m` on a subckt instance replace an `m`
written on a device inside it, where this check multiplies the two (#747), so
write the multiplier at one level only.
