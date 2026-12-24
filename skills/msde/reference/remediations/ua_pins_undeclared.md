# ua_pins_undeclared (split, cosim)

`interface.yaml` maps an analog pin under `ua_pins`, so it leaves the chip on
a Tiny Tapeout analog pad, but `analog/spec/spec.yaml` does not list that pin
under its own `ua_pins`. The analog gates (`sim_tt`, `sim_pvt`, `mc`,
`pex_sim`) never read `interface.yaml`. They put the pad's 500 ohm and 5 pF
only on the ports their own spec lists, so every one of them ran this pin
bare and its pass says nothing about the pin on the chip.

`split` checks this once `analog/spec/spec.yaml` exists. `cosim` checks it
again, because that spec may be written after `split` ran.

**Cheapest fix first:** list the pin in `analog/spec/spec.yaml`, as a list of
port names (`ua_pins: [vctrl]`), not the `{pin: index}` map
`interface.yaml` carries. The refs name each missing pin. Case does not
matter. Then re-run the analog workspace from its `spec_edit`: its benches
now run twice, bare and through the pad.

A bound that then fails with `[pad]` in its message is a design finding. The
block does not meet it on the chip. Fix the design, or the bench if it reads
a node before the pad's load has settled.

**Trap:** do not take the pin out of `interface.yaml`'s `ua_pins`. Nothing
would then route it to its pad (`top_harden` reads only that map). And do not
scope every measure on it `pad: bare` to get the pass back: that is for a
measure whose spec says it assumes a bare pin.
