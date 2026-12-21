# pex_sim's field solve: the meshes and the longest layout

pex_sim checks each pair of labelled nets in magic's netlist against a
FasterCap field solve of the same GDS (`engine/lib/fieldref.py`). FasterCap's
mesh (`-m`) is relative to the box it solves, the layout with 8 um of
substrate round it, so a larger layout is meshed coarser for the same wires.
This page is the record the size limit, `fieldref.MAX_LAYOUT_UM`, rests on:
change a mesh or the limit only with a new table here.

## The rule

The layout is solved twice, at `-m0.0001` (`SOLVE_ARGS`) and at `-m0.00005`
(`FINE_ARGS`); the fine solve's figures are the ones compared.

- Each matrix must be one a layout can have, or the comparison is "unrun":
  no self C at or below zero, no positive off-diagonal, no net coupled to the
  others by more than 10 % over its self C, no figure that is not a number.
- Each pair over the floor (0.05 fF) is then judged on its own. It is set
  aside, listed in `not_compared` with its figures, when its two entries in
  the fine solve are more than 10 % apart (`MAX_MISMATCH`; the substrate's
  pairs are left out of this test, its panels being the coarsest), or when
  its figure moves by more than 10 % between the two meshes
  (`MAX_MESH_MOVE`).
- A matrix that sets aside more than a third of its pairs (`MAX_SET_ASIDE`,
  the substrate's pairs not counted) is refused whole: that is a solve gone
  wrong, not a few small couplings.

## dac_tile, 45.6 um (the longest layout covered)

`corpus/msde/dac_tile/analog/layout/gen_dac_tile_analog.py`, a box of
61.6 um. Each pair over the floor at 1e-4 and 5e-5, against a 3e-5 solve of
the same layout (190 s; 1e-4 takes 22 s, 5e-5 59 s). 25 pairs are kept, 5 of
the 22 that do not touch the substrate are set aside (23 %, under a third).

| pair | 1e-4 (fF) | 5e-5 (fF) | 3e-5 (fF) | entries apart at 5e-5 | move 1e-4 to 5e-5 | 5e-5 off 3e-5 | kept |
|---|---|---|---|---|---|---|---|
| vss-vsubs | 10.375 | 10.227 | 10.081 | 10.5% (substrate) | 1.4% | 1.4% | yes |
| bmsb-vsubs | 2.587 | 2.623 | 2.601 | 11.0% (substrate) | 1.3% | 0.8% | yes |
| bmsb-vss | 0.208 | 0.214 | 0.215 | 1.6% | 2.5% | 0.9% | yes |
| blsb-vsubs | 2.611 | 2.580 | 2.551 | 9.6% (substrate) | 1.2% | 1.1% | yes |
| blsb-vss | 0.346 | 0.348 | 0.350 | 0.8% | 0.7% | 0.7% | yes |
| blsb-bmsb | 0.361 | 0.364 | 0.365 | 0.1% | 0.8% | 0.1% | yes |
| $4-vsubs | 3.157 | 2.952 | 2.894 | 10.7% (substrate) | 6.5% | 2.0% | yes |
| $4-vss | 0.560 | 0.544 | 0.536 | 3.6% | 2.8% | 1.6% | yes |
| $4-bmsb | 0.825 | 0.853 | 0.850 | 1.8% | 3.3% | 0.4% | yes |
| $4-blsb | 0.849 | 0.843 | 0.829 | 0.1% | 0.6% | 1.7% | yes |
| $5-vsubs | 2.787 | 2.740 | 2.701 | 9.7% (substrate) | 1.7% | 1.4% | yes |
| $5-vss | 0.560 | 0.572 | 0.569 | 3.2% | 2.0% | 0.5% | yes |
| $5-blsb | 0.832 | 0.849 | 0.855 | 1.2% | 2.0% | 0.7% | yes |
| $5-$4 | 0.224 | 0.228 | 0.221 | 0.7% | 2.0% | 3.3% | yes |
| vout-vsubs | 7.367 | 7.129 | 7.010 | 10.0% (substrate) | 3.2% | 1.7% | yes |
| vout-vss | 0.464 | 0.455 | 0.432 | 10.1% | 2.0% | 5.3% | no (apart) |
| vout-$4 | 0.324 | 0.309 | 0.291 | 7.5% | 4.6% | 6.2% | yes |
| vout-$5 | 0.128 | 0.108 | 0.104 | 2.8% | 15.4% | 3.4% | no (moves) |
| $9-vsubs | 10.493 | 10.024 | 9.762 | 8.3% (substrate) | 4.5% | 2.7% | yes |
| $9-vss | 0.183 | 0.168 | 0.167 | 0.6% | 8.6% | 0.1% | yes |
| $9-$5 | 0.080 | 0.068 | 0.069 | 7.2% | 15.3% | 1.6% | no (moves) |
| $9-vout | 0.647 | 0.622 | 0.597 | 8.5% | 3.9% | 4.3% | yes |
| vdd-vsubs | 5.879 | 5.865 | 5.845 | 14.2% (substrate) | 0.2% | 0.3% | yes |
| vdd-vss | 0.623 | 0.611 | 0.588 | 10.9% | 2.0% | 3.8% | no (apart) |
| vdd-bmsb | 0.225 | 0.235 | 0.235 | 3.1% | 4.2% | 0.2% | yes |
| vdd-blsb | 0.236 | 0.238 | 0.238 | 1.1% | 1.0% | 0.2% | yes |
| vdd-$4 | 0.183 | 0.185 | 0.182 | 0.9% | 1.0% | 1.4% | yes |
| vdd-$5 | 0.272 | 0.272 | 0.266 | 4.1% | 0.1% | 2.3% | yes |
| vdd-vout | 0.084 | 0.075 | 0.068 | 20.8% | 10.1% | 10.3% | no (apart, moves) |
| vdd-$9 | 0.722 | 0.702 | 0.672 | 9.4% | 2.8% | 4.5% | yes |

Every kept pair's compared figure (5e-5) is within 6.2 % of its 3e-5 figure,
and within 8.6 % of its 1e-4 figure. The 1e-4 figure alone would be up to
11.3 % off (vout-$4), which is why the fine solve is the one compared.
vout-$5 and $9-$5 are set aside though their 5e-5 figures are within 3.4 %:
the rule cannot tell that from the two meshes it runs, and sets a pair aside
rather than guess. vdd-vout, 0.07 fF between two large nets, is the pair
whose 18-21 % gap kept the whole layout out before the rule judged pairs one
at a time.

## r2r_dac, 37 um

`corpus/ade/r2r_dac/layout/gen_r2r_dac.py`, a box of 53.0 um. Every pair is
kept; each 5e-5 figure is within 3.2 % of its 3e-5 figure.

| pair | 1e-4 (fF) | 5e-5 (fF) | 3e-5 (fF) | entries apart at 5e-5 | move 1e-4 to 5e-5 | 5e-5 off 3e-5 | kept |
|---|---|---|---|---|---|---|---|
| 0-vsubs | 1.298 | 1.279 | 1.267 | 1.1% (substrate) | 1.4% | 1.0% | yes |
| bmsb-vsubs | 1.008 | 1.016 | 1.013 | 1.5% (substrate) | 0.8% | 0.2% | yes |
| blsb-vsubs | 1.009 | 1.010 | 1.010 | 0.9% (substrate) | 0.1% | 0.1% | yes |
| vout-vsubs | 1.606 | 1.607 | 1.591 | 2.2% (substrate) | 0.1% | 1.0% | yes |
| vout-bmsb | 0.115 | 0.117 | 0.120 | 0.5% | 1.9% | 2.0% | yes |
| $6-vsubs | 2.403 | 2.385 | 2.362 | 1.4% (substrate) | 0.7% | 1.0% | yes |
| $6-0 | 0.124 | 0.127 | 0.130 | 0.6% | 2.6% | 2.6% | yes |
| $6-blsb | 0.119 | 0.124 | 0.126 | 0.5% | 4.3% | 1.0% | yes |
| $6-vout | 0.126 | 0.128 | 0.132 | 0.6% | 2.0% | 3.2% | yes |

## Past the limit

sensor_counted, 71 um, moves by up to 39 % between meshes and its osc_en
pairs are 65-85 % apart: it stays out, and pex_sim reports its field
comparison "unrun" with the layout's length.

A solve of dac_tile costs about 81 s of FasterCap over the two meshes, each
under `SOLVE_TIMEOUT` (600 s).
