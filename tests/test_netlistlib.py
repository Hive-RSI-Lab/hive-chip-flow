"""engine/lib/netlistlib.py: SPICE device scanning and device-mutant
generation for bench_strength (docs/design.md 1.5, "### M8."). Hermetic
(pure venv + reads the real PDK tree's own ngspice model files for
known_models - no ngspice invocation)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
sys.path.insert(0, str(ENGINE / "lib"))

import pytest  # noqa: E402

import netlistlib  # noqa: E402
from checklib import CheckError  # noqa: E402

MIRROR_NETLIST = """\
* current mirror
xmref d1 d1 0 0 nfet_03v3 w=4e-6 l=5e-7
xmout d2 d1 0 0 nfet_03v3 w=8e-6 l=5e-7
* a deliberately floating node for the test below
cnoise floaty 0 1f
"""


def toolchain_pdk_root() -> Path:
    eda = REPO / "bin" / "eda"
    proc = subprocess.run([str(eda), "--print-toolchain-root"],
                          capture_output=True, text=True, timeout=30)
    return Path(proc.stdout.strip()) / "foss" / "pdks" / "gf180mcuD"


PDK_ROOT = toolchain_pdk_root()
pytestmark_needs_pdk = pytest.mark.skipif(
    not PDK_ROOT.is_dir(), reason="no PDK tree at this box's default toolchain root")


def test_parse_devices_finds_model_and_nodes_and_params():
    devs = netlistlib.parse_devices(MIRROR_NETLIST)
    assert len(devs) == 2
    ref = devs[0]
    assert ref["ref"] == "xmref"
    assert ref["model"] == "nfet_03v3"
    assert ref["nodes"] == ["d1", "d1", "0", "0"]
    assert ref["params"] == {"w": "4e-6", "l": "5e-7"}


def test_parse_devices_ignores_comments_and_non_x_lines():
    text = "* xfoo bar\n.subckt widget a b\nxreal a b c 0 nfet_03v3 w=1e-6\n.ends\n"
    devs = netlistlib.parse_devices(text)
    assert len(devs) == 1
    assert devs[0]["ref"] == "xreal"


def test_subckt_pins_collected():
    text = ".subckt current_mirror iref iout vdd vss\nxm a b c d nfet_03v3\n.ends\n"
    pins = netlistlib.subckt_pins(text)
    assert pins["current_mirror"] == ["iref", "iout", "vdd", "vss"]


def test_floating_nodes_flags_single_touch_net():
    devs = netlistlib.parse_devices(MIRROR_NETLIST)
    # "floaty" is touched by exactly one device terminal (cnoise) - wait,
    # cnoise is not an x-line so it never enters `devs` at all; floating
    # detection only sees x-line terminals. d1 is touched by 3 terminals
    # (xmref gate+drain, xmout gate) -> not floating. 0 is a global net.
    floating = netlistlib.floating_nodes(devs, declared_pins=set())
    assert "d1" not in floating
    assert "0" not in floating


def test_floating_nodes_real_single_touch_case():
    text = "xm1 out g vss vss nfet_03v3 w=1e-6\nxm2 d2 unused vss vss nfet_03v3 w=1e-6\n"
    devs = netlistlib.parse_devices(text)
    floating = netlistlib.floating_nodes(devs, declared_pins=set())
    assert "unused" in floating


def test_floating_nodes_excludes_declared_pins():
    text = "xm1 out g vss vss nfet_03v3 w=1e-6\n"
    devs = netlistlib.parse_devices(text)
    # "g" only touched once, but declared as a subckt pin - not floating.
    assert "g" not in netlistlib.floating_nodes(devs, declared_pins={"g"})
    assert "g" in netlistlib.floating_nodes(devs, declared_pins=set())


@pytestmark_needs_pdk
def test_known_models_includes_real_gf180_devices():
    models = netlistlib.known_models(PDK_ROOT)
    assert "nfet_03v3" in models
    assert "pfet_03v3" in models
    assert "rm1" in models
    assert "not_a_real_model" not in models


def test_known_models_raises_when_pdk_tree_missing(tmp_path):
    with pytest.raises(CheckError):
        netlistlib.known_models(tmp_path)


def test_parse_sources_finds_bias_current():
    bench = "iref vdd d1 dc 10e-6\nvdd vdd 0 3.3\n"
    srcs = netlistlib.parse_sources(bench)
    assert srcs["iref"]["value"] == "10e-6"
    assert srcs["iref"]["kind"] == "i"


# ------------------------------------------------------------- device_mutants

def test_device_mutants_size_doubled_applies_to_netlist():
    mutants = netlistlib.device_mutants(MIRROR_NETLIST, ["xmout"])
    m = next(m for m in mutants if m["kind"] == "size_doubled")
    assert m["target"] == "netlist"
    out = m["apply"](MIRROR_NETLIST)
    assert "w=1.6e-05" in out or "w=1.6e-5" in out


# a MOSFET w whose doubling passes the model's largest PDK wmax

WIDE_NETLIST = """\
* a diode-connected PMOS as wide as the bins go
XMP_WIDE d1 d1 vdd vdd pfet_03v3 w=w_cpp l=4e-6
xmp_wide_par d2 d1 vdd vdd pfet_03v3 w=4e-6 l=4e-6
"""
WIDE_BENCH = (".include '{{PDK}}/design.spice'\n"
              ".lib '{{PDK}}/models.spice' {{CORNER}}\n"
              ".include '{{NETLIST}}'\n")


def _wide_pdk(tmp_path, cards: str) -> Path:
    (tmp_path / "design.spice").write_text("* no models\n")
    (tmp_path / "models.spice").write_text(cards)
    return tmp_path


TWO_BINS = (".model pfet_03v3.0 pmos\n+ wmin=1e-6\n+ wmax=1e-5\n"
            ".model pfet_03v3.1 pmos\n+ wmin=1e-5\n+ wmax=0.000100001\n"
            ".model pfet_03v3_x.0 pmos\n+ wmax=1\n")


def _wide_size_mutant(pdk, w_cpp):
    return next(m for m in netlistlib.device_mutants(
        WIDE_NETLIST, ["xMP_WIDE"], WIDE_BENCH, {"w_cpp": {"value": w_cpp}},
        pdk) if m["kind"] == "size_doubled")


def test_size_doubled_over_wmax_is_two_parallel_devices(tmp_path):
    m = _wide_size_mutant(_wide_pdk(tmp_path, TWO_BINS), 1e-4)
    assert m["id"] == "xMP_WIDE_size_doubled_w"
    assert m["describe"] == ("xMP_WIDE: w doubled as two parallel devices "
                             "(2w over the model's wmax)")
    lines = m["apply"](WIDE_NETLIST).splitlines()
    assert lines[1] == "XMP_WIDE d1 d1 vdd vdd pfet_03v3 w=w_cpp l=4e-6"
    # the copy's ref steps past the netlist's own xmp_wide_par (any case)
    assert lines[2] == "xMP_WIDE_par2 d1 d1 vdd vdd pfet_03v3 w=w_cpp l=4e-6"
    assert lines[3] == WIDE_NETLIST.splitlines()[2]


def test_size_doubled_within_wmax_is_unchanged(tmp_path):
    # 2w = 100 um is under the largest bin's wmax, over the first bin's
    m = _wide_size_mutant(_wide_pdk(tmp_path, TWO_BINS), 5e-5)
    assert m["describe"] == "xMP_WIDE: w doubled"
    out = m["apply"](WIDE_NETLIST)
    assert "w={(w_cpp)*2}" in out
    assert len(out.splitlines()) == len(WIDE_NETLIST.splitlines())


@pytest.mark.parametrize("cards", [
    ".model nfet_03v3.0 nmos\n+ wmax=1e-4\n",         # no card of this model
    TWO_BINS + ".model pfet_03v3.2 pmos\n+ wmin=1\n",  # a bin without wmax
    TWO_BINS + ".model pfet_03v3.2 pmos\n+ wmax='x'\n",
    None,                                              # no model file
])
def test_size_doubled_keeps_plain_doubling_when_wmax_unreadable(tmp_path,
                                                                cards):
    pdk = _wide_pdk(tmp_path, cards or "")
    if cards is None:
        (pdk / "models.spice").unlink()
    m = _wide_size_mutant(pdk, 1e-4)
    assert m["describe"] == "xMP_WIDE: w doubled"
    assert "w={(w_cpp)*2}" in m["apply"](WIDE_NETLIST)


def test_device_mutants_connection_removed():
    mutants = netlistlib.device_mutants(MIRROR_NETLIST, ["xmref"])
    m = next(m for m in mutants if m["kind"] == "connection_removed")
    out = m["apply"](MIRROR_NETLIST)
    assert "__floating_xmref__" in out
    # only the mutated line changed
    assert "xmout d2 d1 0 0 nfet_03v3 w=8e-6 l=5e-7" in out


BULK_AT_SOURCE_NETLIST = """\
xmtail tail clk VSS vss nfet_03v3 w=4e-6 l=5e-7
xmin dp inp tail vss nfet_03v3 w=2e-6 l=5e-7
"""


def test_connection_removed_floats_the_drain_when_bulk_is_its_own_source():
    # bulk == source (case-insensitive, as spice compares nodes): floating
    # the bulk is a no-op, so the drain is floated instead.
    m = next(m for m in netlistlib.device_mutants(BULK_AT_SOURCE_NETLIST, ["xmtail"])
             if m["kind"] == "connection_removed")
    assert m["id"] == "xmtail_connection_removed"
    assert m["describe"] == "xmtail: drain (bulk tied to its own source) disconnected"
    out = m["apply"](BULK_AT_SOURCE_NETLIST)
    assert out.splitlines()[0].startswith(
        "xmtail __floating_xmtail__ clk VSS vss nfet_03v3")
    assert "xmin dp inp tail vss nfet_03v3" in out


BULK_ELSEWHERE_NETLIST = """\
xmin dp inp tail vss nfet_03v3 w=2e-6 l=5e-7
xmtail tail clk vss vss nfet_03v3 w=4e-6 l=5e-7
"""


def test_connection_removed_floats_the_bulk_when_it_is_not_the_source():
    m = next(m for m in netlistlib.device_mutants(BULK_ELSEWHERE_NETLIST, ["xmin"])
             if m["kind"] == "connection_removed")
    assert m["id"] == "xmin_connection_removed"
    assert m["describe"] == "xmin: bulk disconnected"
    out = m["apply"](BULK_ELSEWHERE_NETLIST)
    assert out.splitlines()[0].startswith(
        "xmin dp inp tail __floating_xmin__ nfet_03v3")
    assert "xmtail tail clk vss vss nfet_03v3" in out


def test_connection_removed_floats_the_last_terminal_of_a_non_mos_device():
    text = "xr1 a b ppolyf_u w=1e-6 l=5e-6\n"
    m = next(m for m in netlistlib.device_mutants(text, ["xr1"])
             if m["kind"] == "connection_removed")
    assert m["describe"] == "xr1: last terminal disconnected"
    assert m["apply"](text).startswith("xr1 a __floating_xr1__ ppolyf_u")


def test_device_mutants_type_flipped_same_rail():
    mutants = netlistlib.device_mutants(MIRROR_NETLIST, ["xmref"])
    m = next(m for m in mutants if m["kind"] == "type_flipped")
    out = m["apply"](MIRROR_NETLIST)
    assert "pfet_03v3" in out
    assert "xmref" in out.splitlines()[1]


def test_device_mutants_bias_halved_targets_bench():
    bench = "iref vdd d1 dc 10e-6\n"
    mutants = netlistlib.device_mutants(MIRROR_NETLIST, ["iref"], bench_text=bench)
    assert len(mutants) == 1
    m = mutants[0]
    assert m["kind"] == "bias_halved"
    assert m["target"] == "bench"
    out = m["apply"](bench)
    assert "5e-06" in out or "5e-6" in out


def test_device_mutants_unknown_ref_is_skipped():
    assert netlistlib.device_mutants(MIRROR_NETLIST, ["xnope"]) == []


def test_device_mutants_only_mutates_its_own_line():
    mutants = netlistlib.device_mutants(MIRROR_NETLIST, ["xmref", "xmout"])
    for m in mutants:
        out = m["apply"](MIRROR_NETLIST)
        other_ref = "xmout" if m["ref"] == "xmref" else "xmref"
        orig_line = next(l for l in MIRROR_NETLIST.splitlines()
                         if l.startswith(other_ref))
        assert orig_line in out


@pytest.mark.parametrize("w, doubled", [("{w_out}", "w={(w_out)*2}"),
                                        ("4u", "w={(4u)*2}")])
def test_size_doubled_wraps_a_non_numeric_value_in_one_expression(w, doubled):
    # ngspice reads `w={w_out}*2` as w_out and drops the `*2`, so the mutant
    # once equalled the baseline and every bench looked too weak
    net = f"xmout out ref 0 0 nfet_03v3 w={w} l=1u\n"
    m = next(m for m in netlistlib.device_mutants(net, ["xmout"])
             if m["kind"] == "size_doubled")
    out = m["apply"](net)
    assert doubled in out and "}*2" not in out


def test_subckt_pins_follows_continuation_lines():
    text = ".subckt dac vout vdd\n* bus\n+ b0 b1\n+ vss\nR1 vout vss 1k\n.ends\n"
    assert netlistlib.subckt_pins(text)["dac"] == ["vout", "vdd", "b0", "b1", "vss"]


@pytestmark_needs_pdk
def test_known_models_includes_standard_cells():
    models = netlistlib.known_models(PDK_ROOT)
    assert "gf180mcu_fd_sc_mcu7t5v0__buf_20" in models


def test_size_doubled_covers_a_pdk_resistor_sized_by_r_width():
    # gf180mcu_fd_pr resistors (rm1, ppolyf_u, ...) take r_width/r_length,
    # not w/l: a resistor leg must still get its size_doubled mutant, or
    # bench_strength scores a ratio-sized ladder on disconnects alone.
    text = "xrmsb bmsb vout rm1 r_length={r_length} r_width=1e-6\n"
    mutants = [m for m in netlistlib.device_mutants(text, ["xrmsb"])
               if m["kind"] == "size_doubled"]
    assert [m["id"] for m in mutants] == ["xrmsb_size_doubled_r_width"]
    out = mutants[0]["apply"](text)
    assert out.startswith("xrmsb bmsb vout rm1 r_length={r_length} r_width=2e-06")


def test_size_doubled_falls_back_to_r_length_without_r_width():
    text = "xr1 a b rm1 r_length={r_length}\n"
    m = next(m for m in netlistlib.device_mutants(text, ["xr1"])
             if m["kind"] == "size_doubled")
    assert m["id"] == "xr1_size_doubled_r_length"
    assert "r_length={(r_length)*2}" in m["apply"](text)


def test_connection_removed_floats_a_three_terminal_resistors_first_terminal():
    # ppolyf_u is `r0 r1 body`: the body carries only parasitics, so
    # floating it changes nothing a bench can see (ring_osc_div's five
    # survivors, deltas ~0). A resistor's first terminal is floated instead,
    # the same stronger-mutant rule as a MOSFET's bulk tied to its source.
    text = ("xr1 s1 vss vss ppolyf_u r_width={r_width} r_length={r_length}\n"
            "xr2 s2 vss vss ppolyf_u r_width={r_width} r_length={r_length}\n")
    m = next(m for m in netlistlib.device_mutants(text, ["xr1"])
             if m["kind"] == "connection_removed")
    assert m["id"] == "xr1_connection_removed"
    assert m["describe"] == ("xr1: first terminal (a resistor's body carries "
                             "only parasitics) disconnected")
    out = m["apply"](text)
    assert out.splitlines()[0].startswith("xr1 __floating_xr1__ vss vss ppolyf_u")
    assert out.splitlines()[1] == text.splitlines()[1]


# ------------------------------------------------ simulator tolerances

def test_spice_number_reads_scale_suffixes_and_refuses_an_expression():
    assert netlistlib.spice_number("0.2n") == pytest.approx(2e-10)
    assert netlistlib.spice_number("1meg") == 1e6
    assert netlistlib.spice_number("5e-7") == 5e-7
    assert netlistlib.spice_number("20us") == pytest.approx(2e-5)
    assert netlistlib.spice_number("{t_stop}") is None


def test_tran_max_steps_reads_tmax_or_ngspice_default():
    deck = (".tran 1n 1u\n* tran 1 2 3 4\n.control\n"
            "tran 0.1n 20u 0 0.2n uic\n.endc\n")
    # .tran 1n 1u: min(1n, 1u/50) = 1n; the control line's own tmax 0.2n
    assert netlistlib.tran_max_steps([deck]) == pytest.approx([1e-9, 2e-10])
    assert netlistlib.tran_max_steps([".tran 1u 10u\n"]) == pytest.approx(
        [2e-7])
    assert netlistlib.tran_max_steps(["op\n"]) == []
    with pytest.raises(ValueError):
        netlistlib.tran_max_steps([".tran 1n {tend}\n"])



def test_source_edges_reads_pulse_and_changing_pwl_segments():
    text = ("vclk clk 0 pulse(0 3.3 1n 50p 60p 1n 2n)\n"
            "vin in 0 pwl(0 0 1n 0 1.1n 1 5n 1)\n"
            "vz z 0 pulse(0 1 0 0 0 1n 2n)\n"      # zero edges: tstep, unread
            "vp p 0 pulse(0 1 0 {tr} {tr} 1n 2n)\n"  # expression: unread
            "r1 a b pulse(0 1 0 1p 1p)\n")          # not a source line
    assert sorted(netlistlib.source_edges(text)) == pytest.approx(
        [50e-12, 60e-12, 0.1e-9])


def test_tran_step_coarse_flags_a_step_coarser_than_edge_over_25():
    src = "vclk clk 0 pulse(0 3.3 1n 50p 50p 1n 2n)\n"
    # ngspice default: min(10p, 20n/50) = 10p > 50p/25 = 2p
    got = netlistlib.tran_step_coarse(src + ".tran 10p 20n\n")
    assert got == pytest.approx({"tmax": 10e-12, "edge": 50e-12, "limit": 2e-12})
    assert netlistlib.tran_step_coarse(src + ".tran 10p 20n 0 2p\n") is None
    assert netlistlib.tran_step_coarse(".tran 10p 20n\n") is None  # no edge
    assert netlistlib.tran_step_coarse(src + "op\n") is None       # no tran
    # a .control tran with a `$&` vector cannot be read: not checked
    assert netlistlib.tran_step_coarse(
        src + ".control\ntran 10p $&t_stop 0 $&t_max\n.endc\n") is None


# edges 5n-5.1n and 10.1n-10.2n, again every 20 ns; 0.1 ns step, 45 ns run
COARSE = ("vclk clk 0 pulse(0 3.3 5n 100p 100p 5n 20n)\n.tran 0.1n 45n\n")


@pytest.mark.parametrize("line, hit", [
    ("meas tran x MAX v(q)", True),
    (".measure TRAN x min v(q) from=1n", True),         # to the run's end
    ("meas tran x avg i(vdd) from=6n to=10n", False),
    ("meas tran x avg i(vdd) from=6n to=11n", True),
    ("meas tran x integ i(vdd) from = 26n to = 30n", False),
    ("meas tran x integ i(vdd) from=26n to=30.15n", True),   # 2nd period
    ("meas tran x rms i(vdd) from=5.1n to=10.1n", False),    # only touches
    ("meas tran x pp v(q) from=6n to=$&tend", True),    # not a number
    ("meas tran x pp v(q) from=6n to={tend}", True),
    ("meas tran x find v(q) at=5.05n", True),
    ("meas tran x find v(q) at=8n", False),
    ("meas tran x find v(q) when v(clk)=1 rise=1", False),   # a crossing
    ("meas tran x when v(q)=1 rise=1", False),
    ("meas tran x trig v(clk) val=1 rise=1 targ v(q) val=1 rise=1", False),
    ("let x = vecmax(abs(i(vdd)))", True),
    ("let x = vecmax(outside*time)", False),            # picks a time
    ("let x = vecmax(v(q)*(time gt 6n))", True),        # time only compared
    ("meas ac x max vdb(q)", False),
    ("meas tran x find v(q) when time=5.05n", True),    # as at=
    ("meas tran x find v(q) when time = 8n", False),
    ("let x = vecmax(v(q)*(4n lt time))", True),        # either way round
    ("let x = mean(-i(vdd))", True),
    ("let x = maximum(v(q))", True),
    ("let x = 2*minimum(v(q)) + 1", True),
    ("let x = vecmax(q)", True),                        # a bare node name
    ("let w = v(q) - 1\nlet x = vecmax(w)", True),
    ("let tl = (v(q) gt 1)*time\nlet x = vecmax(tl)", False),
    ("let x = v(q)[10]", False),                        # one point
    ("let d = vector(9)\nlet d[0] = 1\nlet x = vecmax(abs(d))", False),
    ("meas tran a find v(q) at=8n\nlet x = vecmax(a)", False),
    ("let x = vecmax(v(q)*((time-4n) gt 0))", True),
    ("let x = mean(100*(v(q) gt 1))", False),           # a duty cycle: when
    ("let x = 100*mean(v(q) gt 1)", False),
    (".csparam lsb={3.3/16}\nlet d = vector(9)*lsb\nlet x = vecmax(d)", False),
    ("compose d values 1 2 3\nlet x = vecmax(d)", False),
])
def test_measures_across_coarse_edges_reads_the_window(line, hit):
    got = netlistlib.measures_across_coarse_edges(COARSE + line + "\n", ["x"])
    assert bool(got) == hit, got


def test_measures_across_coarse_edges_follows_a_bound_to_its_measure():
    f = netlistlib.measures_across_coarse_edges
    calm = "meas tran a avg v(q) from=6n to=10n\n"
    peak = "meas tran b max v(q)\n"
    # through let, set and echo, whatever the case
    chain = calm + peak + 'let c = 2*B\nset d = "$&c"\necho "E = $d"\n'
    assert f(COARSE + chain, ["e"]) == ["b MAX"]
    assert f(COARSE + calm + peak, ["a"]) == []      # b is not bounded
    assert f(COARSE + calm + peak, ["a", "b"]) == ["b MAX"]
    # a bound no line gives a value to could rest on any measure
    assert f(COARSE + calm + peak, ["v(q)"]) == ["b MAX"]
    assert f(COARSE + peak, []) == []
    # a .meas over two lines
    assert f(COARSE + "meas tran b max v(q)\n+ from=6n to=10n\n", ["b"]) == []


@pytest.mark.parametrize("deck, scored, hit", [
    # a loop's names stand for each of its results
    ("foreach i 1 2\nmeas tran pk$i max v(q)\nend\n", "pk2", ["pk$i MAX"]),
    ("foreach i 1 2\nlet pk_$i = vecmax(v(q$i))\nend\n", "pk_1",
     ["pk_$i VECMAX"]),
    ("foreach i 1 2\nmeas tran pk$i max v(q)\nend\nlet b = 1\n", "b", []),
    ("foreach i 1 2\nmeas tran v$i max v(q)\nend\n"
     "meas tran vout find v(q) at=8n\n", "vout", []),
    ("foreach i $list\nmeas tran v$i max v(q)\nend\n", "vout", ["v$i MAX"]),
    # a node's name is not the measure of the same name
    ("meas tran out max v(q)\nmeas tran b find v(out) at=8n\n", "b", []),
    # each result on an echo line rests on its own value
    ('meas tran a max v(q)\nlet b = 1\necho "A1 = $&a B1 = $&b"\n', "b1", []),
    ('meas tran a max v(q)\nlet b = 1\necho "A1 = $&a B1 = $&b"\n', "a1",
     ["a MAX"]),
    # a verdict set under a test of the measure
    ("meas tran a max v(q)\nlet ok = 0\nif a lt 3.4\nlet ok = 1\nend\n",
     "ok", ["a MAX"]),
    ("meas tran a max v(q)\nif a lt 3.4\nlet c = 1\nend\nlet ok = 1\n",
     "ok", []),
    ("meas tran a max v(q)\nlet n = 0\nif a gt 3.4\nlet n = n + 1\nend\n",
     "n", ["a MAX"]),
    ("meas tran a max v(q)\nlet x = tran1.a\n", "x", ["a MAX"]),
    ("while k lt 3\nmeas tran v$&k max v(q)\nend\n"
     "meas tran vlow find v(q) at=8n\n", "vlow", []),
    ("while k lt 3\nmeas tran v$&k max v(q)\nend\n", "v2", ["v$&k MAX"]),
    # a value guarded by it is its own
    ("meas tran a max v(q)\nmeas tran s find v(q) at=8n\nlet x = -1\n"
     "if a gt 0.1\nlet x = s\nend\n", "x", []),
])
def test_measures_across_coarse_edges_traces_names(deck, scored, hit):
    assert netlistlib.measures_across_coarse_edges(
        COARSE + deck, [scored]) == hit


def test_measures_across_coarse_edges_judges_each_measure_on_its_own_run():
    f = netlistlib.measures_across_coarse_edges
    clk = "vclk clk 0 pulse(0 3.3 5n 100p 100p 5n 20n)\n.control\n"
    settle, fine = "tran 0.1n 45n\n", "tran 0.1n 45n 0 4p\n"
    peak, vec = "meas tran x max v(q)\n", "let x = vecmax(v(q))\n"
    for read in (peak, vec):
        assert f(clk + settle + fine + read, ["x"]) == []
        assert f(clk + fine + settle + read, ["x"])
    # a sweep's or an ac run's vectors have no source edge in them
    for other in ("dc vin 0 1 0.1\n", "ac dec 10 1 1g\n", "op\n"):
        assert f(clk + settle + other + vec, ["x"]) == []
        assert f(clk + other + settle + vec, ["x"])
    # `run` runs the deck's own .tran
    assert f(".tran 0.1n 45n\n" + clk + "op\nrun\n" + vec, ["x"])
    # uic, with anything after it, ends the numbers
    assert f(clk + "tran 0.1n 45n uic from zero\n" + peak, ["x"])
    # a plot picked by its number is that run's
    assert f(clk + settle + fine + "setplot tran1\n" + vec, ["x"])
    assert f(clk + fine + settle + "setplot tran1\n" + vec, ["x"]) == []
    # a run that ends before the edge
    assert f(clk + settle + "tran 0.1n 4n\n" + peak, ["x"]) == []


@pytest.mark.parametrize("source, hit", [
    ("pwl(0 0 8n 0 8.1n 1 40n 1)", True),
    ("pwl(0 0 1n 0 1.1n 1 40n 1)", False),
    ("pwl(0 0 1n 0 1.1n 1 40n 1) r=0", True),        # repeats: when, unread
    ("pwl(0 0 1n 0 1.1n 1 40n 1) td=7n", True),      # starts late
    ("pulse(0 1 {td} 100p 100p 1n 20n)", True),      # delay unread
    ("pulse(0 1 1n 100p 100p 1n {per})", True),      # period unread
    ("pulse(0 1 1n 100p 100p {pw} 20n)", True),      # the fall's time unread
    ("pulse(0 1 1n 100p 100p)", False),              # no pw: never falls
    ("pulse(0 1 1n 100p 100p 1n)", False),           # no period: once
    ("pulse(0 1 1n 100p 100p 1n 6n)", True),         # 7n
    ("pulse(0 1 1n 100p 100p { pw + 1n } 20n)", True),
    ("pulse(0 1 1n 100p 100p {1n*(1+0.5)} 20n)", True),
    ("pulse(0 1 1n 100p 100p '1n + 0.5n' 20n)", True),
    ("pulse 0 1 7n 100p 100p 1n 20n", True),         # no parentheses
    ("pulse 0 1 1n 100p 100p 1n 20n", False),
    ("pulse 0 1 7n 100p 100p 1n 20n ; clock (fast)", True),
    ("pwl 0 0 8n 0 8.1n 1 40n 1", True),
    ("pwl(0 0 1n 0 1.1n 1 40n 1 r=0)", True),        # r inside them
    ("pulse(0 1 1n 0 100p 4.85n 20n)", True),        # rises over one tstep
    ("pulse(0 1 1n 0 100p 4.75n 20n)", False),
])
def test_measures_across_coarse_edges_places_every_edge(source, hit):
    text = (f"vin in 0 {source}\n.tran 0.1n 45n\n"
            "meas tran x max v(q) from=6n to=10n\n")
    assert netlistlib.tran_step_coarse(text)
    got = netlistlib.measures_across_coarse_edges(text, ["x"])
    assert got == (["x MAX"] if hit else [])


def test_an_edge_the_step_resolves_does_not_count():
    # the fast edge is outside the window, the slow one inside it is
    # 40 steps long
    text = ("vclk clk 0 pwl(0 0 1n 0 1.1n 1 40n 1)\n"
            "vin in 0 pwl(0 0 6n 0 10n 1)\n.tran 0.1n 45n\n"
            "meas tran x max v(q) from=5n to=12n\n")
    assert netlistlib.measures_across_coarse_edges(text, ["x"]) == []


def test_no_bench_in_the_repository_bounds_a_peak_across_a_coarse_edge():
    root = Path(netlistlib.__file__).resolve().parents[2]
    benches = [p for d in ("blocks", "corpus") for p in
               sorted((root / d).rglob("tb/*.cir")) if "runs" not in p.parts]
    assert len(benches) > 20
    for bench in benches:
        side = bench.with_name(bench.stem + ".bounds.json")
        if not side.is_file():
            continue
        scored = [b["measure"] for b in json.loads(side.read_text("utf-8"))
                  if b.get("severity", "error") == "error"]
        assert netlistlib.measures_across_coarse_edges(
            bench.read_text("utf-8"), scored) == [], bench


def test_sim_tolerances_defaults_and_the_loosest_option_set():
    assert netlistlib.sim_tolerances(["op\n"]) == {
        "reltol": 1e-3, "abstol": 1e-12, "vntol": 1e-6}
    tol = netlistlib.sim_tolerances([
        ".options reltol = 1e-4 abstol=1p\n+ vntol=2u ; tightened\n",
        ".control\noption reltol=1e-2\n.endc\n"])
    assert tol == pytest.approx({"reltol": 1e-2, "abstol": 1e-12,
                                 "vntol": 2e-6})
    with pytest.raises(ValueError):
        netlistlib.sim_tolerances([".options reltol={r}\n"])
