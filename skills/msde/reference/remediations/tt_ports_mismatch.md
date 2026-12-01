# tt_ports_mismatch

TT wires an analog tile by its LEF: each PIN of the signed-off abstract is a
pad or bus bit, and the `src/project.v` that `custom_gds` ships must declare
the same ports. Release read the top module of that file bit by bit and found
ports the LEF has no pin for, pins the module does not declare, or no module
of the signed-off top at all (`engine/lib/ttship.py`, #506). The message names
each side's extra bits. LibreLane's `VPWR` is read as TT's `VDPWR`; a port
whose width is a parameter is not compared.

Don't edit the LEF or add a waiver: a waiver covers the file's bytes, not
this check. If `src/project.v` is kept by hand in `tt/src/`, make its port
list match the template that `top_harden` hardened (or delete it so release
stages the generated one). If the module is right and the LEF is short, the
harden is stale: fix the wrapper, run `top_harden` again and re-run release.
