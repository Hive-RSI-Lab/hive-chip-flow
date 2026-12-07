"""Fault: flops clocked faster than their liberty min_period
(check_timing's `min_period_violation`, #534). A board-level clock
multiplier drives the flops' clock at 20 times clk, a 1 ns period, under
the gf180mcu flops' min_period (about 0.9 to 1.1 ns at tt, more at the
slow corners). The design was written for it: every register path is a
20-cycle multicycle path, so setup still sees 20 ns and hold its usual
edge. The plant's harden/constraints.sdc declares the fast clock as a
generated clock on the flops' clock pins and the multicycle paths on it.

So setup and hold close as before and only the min-period check can
catch the clock. The primary clock itself cannot be redefined in
constraints.sdc (ttlib.prepare_harden_sdc refuses it), which is why the
fast clock is a generated one. As in plant_timing_min_pulse_width.py, it
is set at the non-tt corners only, so harden's PnR (timed at nom_tt)
never sees it.

check_timing.py reads harden's own output on disk, so this fault runs
check_harden.run() itself first, as plant_timing.py does."""
from pathlib import Path

SDC = """\
# planted: a clock multiplier drives the flops at 20 x clk (1 ns), every
# register path a 20-cycle multicycle path
# (non-tt corners only: ::env(_CURRENT_CORNER_NAME) is the corner timed)
if {[info exists ::env(_CURRENT_CORNER_NAME)]
    && ![string match "*_tt_*" $::env(_CURRENT_CORNER_NAME)]} {
    create_generated_clock -name clk_x20 -source [get_ports clk] \\
        -multiply_by 20 [get_pins -hierarchical */CLK]
    set_multicycle_path -setup 20 -to [get_clocks clk_x20]
    set_multicycle_path -hold 19 -to [get_clocks clk_x20]
    set_multicycle_path -setup -start 20 -from [get_clocks clk_x20]
    set_multicycle_path -hold -start 19 -from [get_clocks clk_x20]
}
"""


def plant(ws: Path) -> None:
    spec = (ws / "spec" / "spec.yaml").read_text(encoding="utf-8")
    if "period_ns: 20\n" not in spec:
        raise RuntimeError(f"{ws / 'spec' / 'spec.yaml'}: expected counter8's "
                           "20 ns clock - the x20 multiplier is keyed to "
                           "its 1 ns fast period")
    harden = ws / "harden"
    harden.mkdir(exist_ok=True)
    (harden / "constraints.sdc").write_text(SDC, encoding="utf-8")

    import check_harden
    payload, _out = check_harden.run(["--workspace", str(ws)])
    if payload.get("status") != "pass":
        raise RuntimeError(
            "plant_timing_min_period.py: harden itself did not pass "
            f"(status {payload.get('status')!r}) - the fault needs a clean "
            f"harden output to check timing against: "
            f"{payload.get('violations')}")
