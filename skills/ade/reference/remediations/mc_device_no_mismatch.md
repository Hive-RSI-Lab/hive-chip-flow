# mc_device_no_mismatch (mc)

Monte Carlo added no device-to-device mismatch to this device, so the sigmas
and the yield in the report leave that spread out (the second case below can
be an exception). With `mc.global` on it can still move with the process. This
is a warning: it does not fail the gate. The message says which case it is:

- the PDK gives the model no mismatch term: every npn, nfet_06v0_nvt, and
  every resistor except nplus_u, pplus_u, npolyf_u and ppolyf_u;
- the instance writes its own `mis_r`, which is kept, and it calls no random
  function itself. The gate does not follow the parameters and functions it
  names: if one of them is random, the device does vary and there is nothing
  to do;
- the instance writes no `r_length`/`r_width`.

**Cheapest fix first:** ask whether a measure hangs on this device matching
another. If none does (a load, a start-up resistor, an ESD part), leave it
and write that in spec.md. If one does, move the matched pair onto one of the
four resistors above, or onto a pnp or any other MOS model, which do carry a
term, and drop a `mis_r` you wrote by hand. If the device has to stay, budget
its mismatch by hand in spec.md: the yield here is better than the real one.

**Trap:** don't write a made-up `mis_r` on a resistor to clear the warning.
The models without a term don't read it, and on the four that do it replaces
the PDK's own number.

MIM and MOS capacitors have no mismatch term either and this warning does not
list them: a ratio of capacitors needs the same budget by hand.
Devices inside a file the netlist or bench includes are not listed either.
