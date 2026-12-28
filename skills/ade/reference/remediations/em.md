# em_wire_over / em_cut_over / em_cut_unplaced / em_net_unsplit / em_res_body_over / em_res_contact_over (em_ir)

Also their transient forms, `em_<x>_rms_over` and `em_<x>_peak_over`.

The `em_ir` gate ran the block's operating-point bench
(`<block>_emir_tb.cir`) on magic's extraction at every corner of the sweep,
and a wire or a cut array carries more DC current than the GF180MCU DRM
allows at 125 C (`engine/reference/em_limits.yaml`). The finding names the
net, the corner and the position in um (a wire's midpoint, or a cut
array's box and GDS layer). The extraction and the per-corner benches are
in `log/em_ir/`.

The limits are never edited per block. Fix the layout generator.

- **em_wire_over**: the wire is too narrow for its current. Widen it in
  the generator (the limit is per um of drawn width: metal1-4 0.67
  mA/um, metal5 1.21 mA/um), or move the whole run to a wider wire on
  another metal. A parallel strap does not clear it: the strap closes a
  loop, and a wire on a loop is charged with the whole net's current. A
  rail carrying the whole block's current needs the most width where it
  meets its pin. When the message gives a "drawn" width and a box in um,
  the gate measured the metal on the GDS: magic can report a wire
  several times wider than it is drawn, so its own width is not proof
  the wire is fine. `spots` lists the net's other lines that are too
  narrow. A closed ring thinner than the whole net needs is refused for
  the same reason, even with no device on it: widen it or open it. If
  the message says the net's name is also on metal "not joined to the
  rest of the net", draw the wire that joins the two pieces. If the
  message says the wires "cannot be measured on the GDS", the net could
  not be followed there: do what em_net_unsplit says for that case.
- **em_cut_over**: too few cuts in one via or contact array for the
  current crossing it (0.18 mA a cut for contact and via1-4, 0.14 mA for
  a poly contact). Draw more cuts there, or move part of the current to a
  second array. The count is the GDS's own: one drawn cut is one cut.
  Only cuts drawn on the net itself are charged with its current, so the
  finding is about the array it names, on that net. Where several arrays
  join the same two pieces of metal, each may be held to all of the current.
  An array is also held to all of the net's current when the drawn net does
  not settle its share, for example when the net's label sits on a second
  piece of metal that is not joined to the first: join the pieces.
  An array that is the only join between two parts of the net is held to
  all that must pass from one to the other, however little the nodes beside
  it carry: a single via in series with a large contact row needs enough
  cuts for all of the row's current. Two arrays further apart that share the
  current are not that, and neither is one the net's label may be on either
  side of: those keep what the nodes beside them carry, so look at them
  yourself.
- **em_cut_unplaced**: the net's current changes layer at the place
  named, and no cut of that net is drawn near it, so no cut was checked for
  that current. Look at the place on the GDS. If a via or contact is missing,
  draw it. If the net's own cut is there but farther away, move it to where
  the wires cross. Another net's cut nearby does not count.

- **em_net_unsplit**: magic drew this net in one piece, with no wire
  resistor, so the gate followed its current over the GDS instead. The
  message names the net and the wire or cut array over its limit, with its
  box in um; `spots` lists the others on the same net. Widen that wire or
  draw more cuts there, as above. The current is taken high where the
  layout does not settle it: a wire or via on a loop is charged with the
  net's whole current, and the message says so. Two via arrays more than
  0.5 um apart that join the same two shapes are such a loop: draw them as
  one array. Put the net's label where the current enters, since
  a contact is charged with what lies on the side away from the label.
  When the message says the net cannot be followed on the GDS, it says why
  (a device it found no contact for, say): fix that first.
- **em_res_body_over**: a PDK poly resistor's body carries more than its
  DRM limit per um of drawn width (PRES.8, LRES.8, HRES.11, PL.10: 1 mA/um).
  Widen the resistor and lengthen it in step so its value holds, or split
  it into parallel legs. The width is the instance's `r_width`.
- **em_res_contact_over**: the contact row at one head of a resistor is too
  short for the current through it (0.14 mA a poly contact). Widen the
  head so it takes more contacts; a wider body gives a wider head.

## The transient forms

A block with `<block>_emir_tran_tb.cir` is also held over that bench's
window to `pulsed:` in em_limits.yaml: the mean |I| against the DC limit
(`em_wire_over` etc.), I_rms against it (`_rms_over`), and the peak
against the limit over its duty, at most 10x (`_peak_over`). The finding
says which. An rms or peak finding on a strap that passes on average is a
strap sized for the mean of a current that comes in pulses: widen it for
the pulse. The bench runs the block through whole periods of its heaviest
steady activity, `tstart` past the settling, with its max step at most the
fastest edge / 25.

A transient puts the wells' and resistor bodies' capacitance current on the
substrate. magic joins the substrate to its net at one spot with no drawn
tap, so the gate charges that current, whole, to every drawn substrate tap
(a contact on P+ COMP outside Nwell): a contact finding on a tap means the
tap needs more cuts. A refusal that the GDS draws no substrate tap means
just that: draw one (layoutlib's P+ tap) and strap it to vss.

**Trap:** don't shrink the bench's current to pass. The bench sets the
block's heaviest DC state on purpose (the code, bias and load that draw
the most supply current); a lighter state is a weaker check, not a fix.
