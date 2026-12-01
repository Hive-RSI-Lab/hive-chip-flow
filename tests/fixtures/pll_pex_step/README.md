Two extracted layouts of blocks/pll/analog (`pll_analog`), drawn by its
layout generator at two sampled sizings and extracted the way pex_sim
hands them to layout_ref/pll_analog_pex_tb.cir (magic RC with
extresist), gzipped:

- `02-0008.pex.spice.gz`: the slow end (vctrl = 0.3 V) runs near 96 MHz.
  At the bench's old 25 ps max step Kvco read 209.4 MHz/V; at 10 ps
  216.74, and at 5 ps 216.73.
- `01-0008.pex.spice.gz`: the slow end runs near 33 MHz, ~1200 steps a
  period at 25 ps, and Kvco still moved 1 %: 49.36 at 25 ps, 48.89 at
  10 ps, 48.81 at 5 ps.

tests/test_pll_analog_pex_tb.py runs the bench on both at its own slow-end
step and at half of it, and asks that Kvco move under 0.5 %.
