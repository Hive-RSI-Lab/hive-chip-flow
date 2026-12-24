# mc_device_no_mismatch (mc)

Monte Carlo ran, but this device sat at its nominal value in every sample,
so the sigmas and the yield in the report leave its spread out. It is a
warning: it does not fail the gate. The message says which case it is:

- the PDK documents no mismatch term for the model: every npn, and every
  resistor except nplus_u, pplus_u, npolyf_u and ppolyf_u;
- the instance writes its own `mis_r` and that value is not random;
- the instance writes no `r_length`/`r_width`.

**Cheapest fix first:** ask whether a measure hangs on this device matching
another. If none does (a load, a start-up resistor, an ESD part), leave it
and write that in spec.md. If one does, move the matched pair onto one of the
four resistors above, or a pnp or MOS pair, which do carry a term, and drop a
`mis_r` you wrote by hand. If the device has to stay, budget its mismatch by
hand in spec.md: the yield here is better than the real one.

**Trap:** don't write a made-up `mis_r` on a resistor to clear the warning.
The models without a term don't read it, and on the four that do it replaces
the PDK's own number.

MIM capacitors have no mismatch term either and this warning does not list
them: a ratio of capacitors needs the same budget by hand.
Devices inside a file the netlist or bench includes are not listed either.
