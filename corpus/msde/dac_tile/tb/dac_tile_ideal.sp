* dac_tile_ideal.sp - behavioral stand-in for dac_tile_analog (analog/
* netlist/dac_tile_analog.cir) in the cosim bench: the same ladder at its
* nominal values (ppolyf_u_1k at ~1k ohm/sq: R = 10um/2um = 5k, 2R = 10k),
* with each CMOS reference inverter replaced by a switch that joins its leg
* to vdd through rp or to vss through rn (a leg goes to vdd when its bit is
* LOW, as in the real cell). rp and rn are the cell's own devices at tt,
* 27 C, 3.3 V: 1.92k and 2.03k for the two pfets at code 00, 1.24k for the
* nfet at code 10. Without them this model settled 19 % faster than the cell.
* Pad load = the analog spec's pad_caps_pf, 1 pF on vout.
*
* Port order is fixed by the cocotbext-ams wrapper (digital input bits LSB
* first, then output pins, then vdd vss): the wrapper's code_<k> is the
* cosim top's code[k] = {bmsb, blsb}[k], and vout is the macro's vout pin
* (ua[0]).
.subckt dac_tile_ideal code_0 code_1 vout vdd vss
.param ru=5k cpad=1p rp=1.95k rn=1.24k
bdl dl vss i = v(code_0,vss) > 0.5*v(vdd,vss) ? v(dl,vss)/{rn} : v(dl,vdd)/{rp}
bdm dm vss i = v(code_1,vss) > 0.5*v(vdd,vss) ? v(dm,vss)/{rn} : v(dm,vdd)/{rp}
rmsb  dm vout {ru}
r2lsb vout n0 {2*ru}
rlsb  dl n0 {ru}
r2msb n0 vss {2*ru}
cp vout vss {cpad}
.ends dac_tile_ideal
