"""Fault: a clock whose low phase is shorter than the flops' liberty
min_pulse_width (check_timing's `min_pulse_width_violation`, #534). The
board's clock buffer distorts the duty cycle: its falling edge arrives
9.9 ns after the ideal one while its rising edge is on time, so of the
20 ns period clk is high 19.9 ns and low 0.1 ns, under the gf180mcu
flops' min_pulse_width_low (about 0.9 ns). The plant's
harden/constraints.sdc declares that as a fall-only source latency on clk.

counter8 clocks on rising edges only and every rising edge is unmoved, so
setup and hold slack are what they were: only the pulse-width check can
catch it. The primary clock itself cannot be redefined in
constraints.sdc (ttlib.prepare_harden_sdc refuses it), which is why the
distortion is a latency and not a -waveform. As in
plant_timing_corner_sdc.py, it is set at the non-tt corners only, so
harden's PnR (timed at nom_tt) never sees it.

check_timing.py reads harden's own output on disk, so this fault runs
check_harden.run() itself first, as plant_timing.py does."""
from pathlib import Path

SDC = """\
# planted: the clock buffer delays clk's falling edge by 9.9 ns, its rising
# edge not at all, leaving a 0.1 ns low phase
# (non-tt corners only: ::env(_CURRENT_CORNER_NAME) is the corner timed)
if {[info exists ::env(_CURRENT_CORNER_NAME)]
    && ![string match "*_tt_*" $::env(_CURRENT_CORNER_NAME)]} {
    set_clock_latency -source -fall 9.9 [get_clocks clk]
}
"""


def plant(ws: Path) -> None:
    spec = (ws / "spec" / "spec.yaml").read_text(encoding="utf-8")
    if "period_ns: 20\n" not in spec:
        raise RuntimeError(f"{ws / 'spec' / 'spec.yaml'}: expected counter8's "
                           "20 ns clock - the 9.9 ns fall latency is keyed to "
                           "its 10 ns low phase")
    harden = ws / "harden"
    harden.mkdir(exist_ok=True)
    (harden / "constraints.sdc").write_text(SDC, encoding="utf-8")

    import check_harden
    payload, _out = check_harden.run(["--workspace", str(ws)])
    if payload.get("status") != "pass":
        raise RuntimeError(
            "plant_timing_min_pulse_width.py: harden itself did not pass "
            f"(status {payload.get('status')!r}) - the fault needs a clean "
            f"harden output to check timing against: "
            f"{payload.get('violations')}")
