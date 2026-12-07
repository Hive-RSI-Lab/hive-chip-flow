"""Fault: a gated clock whose enable misses its gating setup check
(check_timing's `clock_gating_violation`, #534). counter8 is given a clock
gate: it counts on every other clk edge, clocked by `clk & en`, where en
is a falling-edge flop that toggles (the glitch-free AND-gate shape: en
changes only while clk is low). OpenSTA infers a gated-clock check on
that AND: en must settle before clk rises, half a period after it is
launched. The plant's harden/constraints.sdc then asks the gate for more
enable setup margin (12 ns) than that half period leaves, as a board whose
clock buffer drifts the duty cycle would need.

Setup, not hold: a gated-clock hold miss folds into the -min checks, which
LibreLane's hold checker (HOLD_VIOLATION_CORNERS '*') turns into a harden
failure before the timing gate runs, as with removal. The gating setup
side folds into -max, informational there, so harden completes and only
the timing gate can catch it. A liberty integrated clock-gate cell would
not do: its enable is timed by ordinary setup arcs, reported as setup,
not as a gated-clock check. As in plant_timing_corner_sdc.py, the margin
is set at the non-tt corners only, so harden's PnR (timed at nom_tt)
never sees it; the flops' own setup and hold are unchanged by it.

check_timing.py reads harden's own output on disk, so this fault runs
check_harden.run() itself first, as plant_timing.py does."""
from pathlib import Path

OLD = "  always @(posedge clk) begin\n"
NEW = """\
  // planted: count on every other edge through an AND clock gate
  reg en;
  always @(negedge clk)
    en <= rst | ~en;
  wire gclk = clk & en;
  always @(posedge gclk) begin
"""

SDC = """\
# planted: the clock gate needs 12 ns of enable setup margin
# (non-tt corners only: ::env(_CURRENT_CORNER_NAME) is the corner timed)
if {[info exists ::env(_CURRENT_CORNER_NAME)]
    && ![string match "*_tt_*" $::env(_CURRENT_CORNER_NAME)]} {
    set_clock_gating_check -setup 12 [get_clocks clk]
}
"""


def plant(ws: Path) -> None:
    rtl = ws / "rtl" / "counter8.v"
    text = rtl.read_text(encoding="utf-8")
    if OLD not in text:
        raise RuntimeError(f"{rtl}: expected counter8's posedge clk always "
                           "block - has the RTL changed?")
    rtl.write_text(text.replace(OLD, NEW, 1), encoding="utf-8")
    spec = (ws / "spec" / "spec.yaml").read_text(encoding="utf-8")
    if "period_ns: 20\n" not in spec:
        raise RuntimeError(f"{ws / 'spec' / 'spec.yaml'}: expected counter8's "
                           "20 ns clock - the 12 ns margin is keyed to its "
                           "10 ns half period")
    harden = ws / "harden"
    harden.mkdir(exist_ok=True)
    (harden / "constraints.sdc").write_text(SDC, encoding="utf-8")

    import check_harden
    payload, _out = check_harden.run(["--workspace", str(ws)])
    if payload.get("status") != "pass":
        raise RuntimeError(
            "plant_timing_clock_gating.py: harden itself did not pass "
            f"(status {payload.get('status')!r}) - the fault needs a clean "
            f"harden output to check timing against: "
            f"{payload.get('violations')}")
