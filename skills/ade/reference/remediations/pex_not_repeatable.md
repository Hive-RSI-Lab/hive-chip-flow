# pex_not_repeatable (pex_sim)

`pex_sim` extracts the GDS once for the bench and four more times from
folders with longer paths. The pinned magic can write a different netlist
for the same GDS when the path changes: a net split in two with a resistor
between the parts, or not. The finding names the nets that came back
different, and `repeatability.different` in the report has each one's R and
C in both readings, with the path of the second netlist.

The second netlist is benched too, at the same corners. The finding is an
error when a bounded measure moves between the two, or when a device's size
or wiring or a `symmetric_nets` verdict changes. It is a warning when none of
that happened. When the bench does not run on the second netlist the gate
stops with exit 2, and the message names the nets. No finding does
not prove the extraction repeatable: it says five paths gave one netlist. The
scaled R and C runs and the filled tile are not read again. Routes to `review`.

**Fix:** on an error, open both netlists at the named nets and decide from
the layout which reading is right. A wider or shorter wire, or a label on
the net, can make magic read it the same way each time; run the gate again
to see. If the devices differ, treat the extraction as wrong. On a warning,
nothing has to change; say in the review that the net's R is uncertain.

**Trap:** never rerun the gate from another folder until the finding goes
away, and never widen the bound to cover both readings: the layout has one
resistance, and the gate does not know which reading has it.
