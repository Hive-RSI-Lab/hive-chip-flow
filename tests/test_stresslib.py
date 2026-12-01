"""engine/lib/stresslib.py and the pex_sim stage on top of it: the DRM
14.1.4.2 allowance, one test per bound, each with the case just past it."""
from __future__ import annotations

import struct
import sys
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "scripts"))
sys.path.insert(0, str(REPO / "engine" / "lib"))

import check_pex_sim  # noqa: E402
import stresslib  # noqa: E402
from checklib import CheckError  # noqa: E402

LIMITS = stresslib.load_limits()
DC = 3.63
NS = 1e-9
PERIOD = 80 * NS
WIN = stresslib.Window("cycles", 0.0, 10 * PERIOD, PERIOD)


def pulses(over_v, width, period=PERIOD, count=10, base=3.3, end=None):
    """A flat `base`, with a pulse crossing DC by `over_v` for `width` each
    cycle: a square top on 1 fs edges, so width and peak are exact."""
    t, v, edge = [0.0], [base], 1e-15
    for k in range(count):
        a = (k + 0.25) * period
        t += [a - edge, a, a + width, a + width + edge]
        v += [base, DC + over_v, DC + over_v, base]
    stop = end if end is not None else count * period
    return np.array(t + [stop]), np.array(v + [base])


def one_pulse(over_v, width, at=2e-6, stop=20e-6):
    return pulses(over_v, width, period=at * 4, count=1, end=stop)


def score(pair, windows=()):
    return stresslib.score_gate(*pair, list(windows), LIMITS)


def test_limits_cite_the_section_and_say_they_are_ours():
    ox = LIMITS["gate_oxide"]
    assert "14.1.4.2" in ox["citation"]
    assert "not fitted to any macro" in " ".join(ox["own_numbers"].split())
    assert ox["repeating"] == {"peak_over_v": 0.1, "time_over_share": 0.02,
                              "share_band_v": 0.05}
    assert ox["one_off"] == {"peak_over_v": 0.3, "time_over_s": 1e-6,
                             "near_bound_v": 0.01}


def test_under_the_limit_is_clean():
    assert score(pulses(-0.01, 10 * NS), [WIN]) is None


def test_under_the_floor_is_not_an_excursion():
    assert score(pulses(0.0009, 40 * NS), [WIN]) is None
    # just past the floor it is an excursion: inside the share band it
    # passes, but only through the band, and is listed so
    found = score(pulses(0.0011, 40 * NS), [WIN])
    assert found["status"] == "allowance"
    assert found["rows"][0]["band_only"] is True


def test_repeating_inside_every_bound_passes_only_through_the_allowance():
    found = score(pulses(0.08, 1 * NS), [WIN])
    assert found["status"] == "allowance"
    row = found["rows"][0]
    assert row["kind"] == "repeating"
    assert row["share"] == pytest.approx(1 / 80, rel=1e-3)
    assert row["peak_over_v"] == pytest.approx(0.08, abs=1e-9)


def test_repeating_peak_past_the_bound_fails():
    assert score(pulses(0.099, 1 * NS), [WIN])["status"] == "allowance"
    found = score(pulses(0.101, 1 * NS), [WIN])
    assert found["status"] == "fail"
    assert "repeating peak" in found["reasons"][0]


def test_repeating_share_past_the_bound_fails():
    assert score(pulses(0.08, 1.5 * NS), [WIN])["status"] == "allowance"
    found = score(pulses(0.08, 1.7 * NS), [WIN])
    assert found["status"] == "fail"
    assert "of a cycle" in found["reasons"][0]


def test_time_inside_the_band_does_not_count_toward_the_share():
    # 40 mV over for 10% of each cycle: the share counts only time more than
    # 50 mV over, so it passes, and the row says it rests on the band
    found = score(pulses(0.04, 8 * NS), [WIN])
    assert found["status"] == "allowance"
    row = found["rows"][0]
    assert row["share"] == 0
    assert row["share_over_dc"] == pytest.approx(0.1, rel=1e-3)
    assert row["band_only"] is True


def test_time_just_past_the_band_counts():
    found = score(pulses(0.051, 8 * NS), [WIN])
    assert found["status"] == "fail"
    assert "more than 50 mV over the limit" in found["reasons"][0]


def test_the_band_does_not_move_the_peak_bound():
    found = score(pulses(0.101, 0.1 * NS), [WIN])
    assert found["status"] == "fail"
    assert "repeating peak" in found["reasons"][0]


def test_a_pass_inside_the_share_without_the_band_is_not_band_only():
    row = score(pulses(0.08, 1 * NS), [WIN])["rows"][0]
    assert row["band_only"] is False


def test_the_report_lists_band_only_devices_with_peak_and_share():
    found = score(pulses(0.04, 8 * NS), [WIN])
    clean = score(pulses(0.08, 1 * NS), [WIN])
    common = {"class": "gate", "label": "x", "pair": "Vgs", "corner": "tt",
              "deck": "d"}
    rows = [{**common, "device": "XB", **found}, {**common, "device": "XA", **clean}]
    rep = stresslib.summarise(rows, 1, 2, LIMITS, {})
    assert [r["device"] for r in rep["share_band_only"]] == ["XB"]
    listed = rep["share_band_only"][0]
    assert listed["peak_over_v"] == pytest.approx(0.04, abs=1e-9)
    assert listed["share_over_dc"] == pytest.approx(0.1, rel=1e-3)
    assert rep["bounds"]["repeating"]["share_band_v"] == 0.05


def test_share_is_the_worst_single_cycle_not_the_average():
    t, v = pulses(0.08, 1 * NS, count=10)
    extra = 7.25 * PERIOD + 10 * NS
    keep = np.argsort(np.r_[t, extra, extra + 1e-15, extra + 2 * NS, extra + 2 * NS + 1e-15])
    t2 = np.r_[t, extra, extra + 1e-15, extra + 2 * NS, extra + 2 * NS + 1e-15][keep]
    v2 = np.r_[v, 3.3, DC + 0.08, DC + 0.08, 3.3][keep]
    assert score((t2, v2), [WIN])["status"] == "fail"


def test_cycle_average_at_the_limit_fails_with_the_excursion_inside_bounds():
    t = np.array([0, 0.25, 0.25 + 1e-6, 0.26, 0.26 + 1e-6, 1.0]) * PERIOD
    t = np.concatenate([t + k * PERIOD for k in range(10)])
    v = np.tile([3.629, 3.629, 3.7, 3.7, 3.629, 3.629], 10)
    # a mean of 3.63 V with 1% of the cycle over, by raising the base a hair
    found = score((t, v + 0.0009), [WIN])
    assert found["status"] == "fail"
    assert any("cycle average" in r for r in found["reasons"])


def test_one_off_edge_inside_the_bounds():
    found = score(one_pulse(0.25, 0.9e-6))
    assert found["status"] == "allowance"
    assert found["rows"][0]["kind"] == "one_off"
    assert found["rows"][0]["time_over_s"] == pytest.approx(0.9e-6, rel=1e-3)


def test_one_off_peak_past_the_bound_fails():
    assert "one-off peak" in score(one_pulse(0.31, 0.1e-6))["reasons"][0]


def test_one_off_time_past_the_bound_fails():
    assert "bound 1 us" in score(one_pulse(0.05, 1.1e-6))["reasons"][0]


def test_a_short_kick_on_a_sub_microvolt_creep_passes():
    """A node an on switch holds at the rail reads ~0.6 uV over it for as
    long as it is held; a 1 ns kick on top is timed from the floor, not
    from the creep."""
    t = np.array([0, 1e-6, 1e-6 + 1e-15, 3e-6, 3e-6 + 1e-15, 3e-6 + NS,
                  3e-6 + NS + 1e-15, 5e-6, 5e-6 + 1e-15, 6e-6])
    v = np.array([3.3, 3.3, DC + 0.6e-6, DC + 0.6e-6, DC + 0.06, DC + 0.06,
                  DC + 0.6e-6, DC + 0.6e-6, 3.3, 3.3])
    found = score((t, v))
    assert found["status"] == "allowance", found["reasons"]
    row = found["rows"][0]
    assert row["time_over_s"] == pytest.approx(NS, rel=1e-3)
    assert row["time_over_rail_s"] == pytest.approx(4e-6, rel=1e-3)


def test_a_few_millivolts_held_for_two_microseconds_still_fails():
    found = score(one_pulse(0.003, 2e-6))
    assert found["status"] == "fail"
    assert any("bound 1 us" in r for r in found["reasons"])
    assert found["rows"][0]["time_over_s"] == pytest.approx(2e-6, rel=1e-3)


def test_under_the_floor_held_to_the_end_of_the_run_is_noise():
    t = np.array([0, 1e-6, 1e-6 + 1e-12, 1.2e-6])
    assert score((t, np.array([3.3, 3.3, DC + 0.5e-3, DC + 0.5e-3]))) is None


def test_an_excursion_held_to_the_end_of_the_run_fails_however_small():
    t = np.array([0, 1e-6, 1e-6 + 1e-12, 1.2e-6])
    found = score((t, np.array([3.3, 3.3, 3.64, 3.64])))
    assert found["status"] == "fail"
    assert any("when the run ends" in r for r in found["reasons"])


def _cut_clock(count=9):
    """`count` whole pulses, then one more that is still up when the run
    ends 5 ns after it rises: a free-running clock cut mid-pulse."""
    t, v = pulses(0.02, 10 * NS, count=count, end=(count + 0.2) * PERIOD)
    rise = (count + 0.25) * PERIOD
    return (np.append(t, [rise, rise + 1e-15, rise + 5 * NS]),
            np.append(v, [3.3, DC + 0.02, DC + 0.02]))


def test_a_clock_cut_by_the_run_end_fails_with_the_window_hint():
    found = score(_cut_clock())
    assert found["status"] == "fail"
    assert any("when the run ends" in r for r in found["reasons"])
    assert "repeating window" in found["hints"][0]
    assert f"every {PERIOD:.4g} s" in found["hints"][0]
    assert not any("repeating window" in r for r in found["reasons"])
    detail = stresslib.gate_detail(found)
    assert detail.index("when the run ends") < detail.index("hint: crossed")


def test_a_held_level_or_too_few_crossings_get_no_window_hint():
    t = np.array([0, 1e-6, 1e-6 + 1e-12, 1.2e-6])
    assert "hints" not in score((t, np.array([3.3, 3.3, 3.64, 3.64])))
    assert "hints" not in score(_cut_clock(count=1))
    found = score(_cut_clock(count=2))
    assert found["status"] == "fail" and "hints" in found
    t, v = _cut_clock()
    t[-3:] += 3 * PERIOD
    assert "hints" not in score((t, v))           # the last rise is off rhythm
    t, v = _cut_clock()
    t[-1] += 50 * PERIOD
    assert "hints" not in score((t, v))           # on rhythm, then held for 50


def test_a_cycle_mean_over_the_limit_by_less_than_the_floor_still_fails():
    t = np.linspace(0, PERIOD, 801)
    v = np.full(801, DC + 0.2e-3)
    v[100:180] = DC + 3e-3
    win = stresslib.Window("w", 0.0, PERIOD, PERIOD)
    found = score((t, v), [win])
    mean = found["rows"][0]["cycle_mean_v"]
    assert DC < mean < DC + LIMITS["gate_oxide"]["floor_v"]
    assert any("cycle average" in r for r in found["reasons"])


def test_a_repeating_window_does_not_excuse_an_excursion_outside_it():
    win = stresslib.Window("late", 40 * PERIOD, 50 * PERIOD, PERIOD)
    assert "one-off peak" in score(pulses(0.31, 1 * NS), [win])["reasons"][0]


def test_an_excursion_straddling_a_window_answers_to_both_sets():
    t = np.array([0, 2e-7, 2e-7 + 1e-15, 0.3e-6 + 2e-6, 0.3e-6 + 2e-6 + 1e-15, 4e-6])
    v = np.array([3.3, 3.3, 3.68, 3.68, 3.3, 3.3])
    win = stresslib.Window("w", 0.0, 1e-6, 1e-6)
    found = score((t, v), [win])
    assert found["status"] == "fail"
    assert {r["kind"] for r in found["rows"]} == {"repeating", "one_off"}
    assert any("bound 1 us" in r for r in found["reasons"])


def test_junction_is_reported_over_the_reference_and_fails_at_breakdown():
    t = np.array([0.0, 1e-9, 2e-9])
    seen = stresslib.score_junction(t, np.array([3.3, 3.656, 3.3]), 7.0, 3.63)
    assert seen["peak_v"] == pytest.approx(3.656) and not seen["over_breakdown"]
    assert stresslib.score_junction(t, np.array([3.3, 3.6, 3.3]), 7.0, 3.63) is None
    assert stresslib.score_junction(
        t, np.array([3.3, -7.1, 3.3]), 7.0, 3.63)["over_breakdown"]


NETLIST = """* extracted
.subckt top a g vdd vss
X0 a g.t1 vss.t2 vss nfet_03v3 w=1u l=0.28u
+ m=1
X1 a g.t2 vdd.t1 vdd pfet_03v3 w=2u l=0.28u
X2 mid vss cap_nmos_03v3_b c_length=1u c_width=1u
X3 mid a ppolyf_u r_width=1u
.ends
"""
REF = """.subckt top a g vdd vss
XMN_INV a g vss vss nfet_03v3 w=1u l=0.28u
.ends
"""


def parsed():
    devices, others = stresslib.parse_devices(NETLIST, "top")
    stresslib.label_devices(devices, REF, "top")
    stresslib.vectors_of(devices, ["a", "g", "vdd", "vss"], ["out", "in", "vdd", "0"])
    return devices, others


def test_parse_labels_and_vectors():
    devices, others = parsed()
    assert [d["model"] for d in devices] == ["nfet_03v3", "pfet_03v3", "cap_nmos_03v3_b"]
    assert others == {"ppolyf_u": 1}
    assert devices[0]["label"] == "XMN_INV"
    assert devices[1]["label"].startswith("X1 (pfet")
    assert devices[0]["vectors"] == ["out", "xdut.g.t1", "xdut.vss.t2", None]
    assert devices[2]["vectors"] == ["xdut.mid", None]


def test_a_model_with_no_limit_is_a_refusal():
    devices = [{"name": "X9", "model": "nfet_06v0", "nodes": list("dgsb")}]
    with pytest.raises(CheckError, match="no limit"):
        stresslib.check_models(devices, LIMITS, "x")
    with pytest.raises(CheckError, match="no MOS device"):
        stresslib.check_models([], LIMITS, "x")


def test_a_nested_subcircuit_is_a_refusal():
    text = ".subckt top a\nX1 a inner\n.ends\n.subckt inner a\n.ends\n"
    _, others = stresslib.parse_devices(text, "top")
    with pytest.raises(CheckError, match="flat"):
        stresslib.check_flat(text, "top", others)


def write_raw(path: Path, t, waves: dict):
    names = ["time", *waves]
    head = ["Title: t", "Date: d", "Plotname: Transient Analysis", "Flags: real",
            f"No. Variables: {len(names)}", f"No. Points: {len(t)}", "Variables:"]
    head += [f"\t{i}\t{'time' if n == 'time' else f'v({n})'}\t"
             f"{'time' if n == 'time' else 'voltage'}" for i, n in enumerate(names)]
    head.append("Binary:\n")
    rows = np.column_stack([t, *waves.values()])
    path.write_bytes("\n".join(head).encode() + struct.pack(
        f"<{rows.size}d", *rows.ravel()))


def test_binary_raw_rejects_a_truncated_file(tmp_path):
    raw = tmp_path / "a.raw"
    write_raw(raw, np.array([0.0, 1.0]), {"x": np.array([1.0, 2.0])})
    t, store = stresslib.read_binary_raw(raw)
    assert list(t) == [0.0, 1.0] and store["columns"]["x"] == 1
    raw.write_bytes(raw.read_bytes()[:-8])
    with pytest.raises(CheckError, match="data bytes"):
        stresslib.read_binary_raw(raw)


def test_score_run_reads_gate_to_ground_and_every_pair(tmp_path):
    devices, _ = parsed()
    raw = tmp_path / "a.raw"
    t = np.array([0.0, 1e-7, 1e-7 + 1e-15, 2e-7, 2e-7 + 1e-15, 1e-6])
    bump = np.array([0, 0, 0.7, 0.7, 0, 0])
    waves = {v: np.full(6, 0.0) for d in devices for v in d["vectors"] if v}
    waves["xdut.g.t1"] = 3.3 + bump
    write_raw(raw, t, waves)
    tt, store = stresslib.read_binary_raw(raw)
    rows = stresslib.score_run(tt, store, devices, [], LIMITS)
    gate = {(r["device"], r["pair"]): r for r in rows if r["class"] == "gate"}
    assert ("X0", "Vgb") in gate
    assert gate[("X0", "Vgb")]["status"] == "fail"       # 370 mV over, past the one-off peak


THICK = NETLIST.replace("nfet_03v3", "nfet_05v0").replace("pfet_03v3", "pfet_05v0")


def test_the_5v_class_cites_the_manual_and_keeps_3v3_at_3p63():
    assert LIMITS["gate_oxide"]["dc_limit_v"] == 3.63
    assert LIMITS["junction"]["dc_reference_v"] == 3.63
    thick = LIMITS["classes"]["05v0"]
    assert thick["gate_oxide"]["dc_limit_v"] == 5.5
    assert thick["junction"]["dc_reference_v"] == 5.5
    cite = " ".join(thick["gate_oxide"]["citation"].split())
    assert "14.1.2" in cite and "14.1.4.2" in cite
    for model in ("nfet_05v0", "pfet_05v0"):
        assert LIMITS["models"][model] == {"kind": "mos", "breakdown_v": 8.5,
                                           "class": "05v0"}
    own = stresslib.device_limits("nfet_05v0", LIMITS)
    # the allowance rules are the shared ones, only the levels move
    assert own["gate_oxide"]["repeating"] == LIMITS["gate_oxide"]["repeating"]
    assert own["gate_oxide"]["one_off"] == LIMITS["gate_oxide"]["one_off"]
    assert own["gate_oxide"]["floor_v"] == LIMITS["gate_oxide"]["floor_v"]
    assert stresslib.device_limits("nfet_03v3", LIMITS) is LIMITS


def test_a_model_naming_an_unknown_class_is_refused(tmp_path):
    import yaml
    data = yaml.safe_load(stresslib.LIMITS_FILE.read_text(encoding="utf-8"))
    data["models"]["nfet_05v0"]["class"] = "nope"
    bad = tmp_path / "limits.yaml"
    bad.write_text(yaml.safe_dump(data))
    with pytest.raises(CheckError, match="names class nope"):
        stresslib.load_limits(bad)


def _gate_bump(tmp_path, netlist, level):
    devices, _ = stresslib.parse_devices(netlist, "top")
    stresslib.label_devices(devices, REF, "top")
    stresslib.vectors_of(devices, ["a", "g", "vdd", "vss"], ["out", "in", "vdd", "0"])
    raw = tmp_path / "a.raw"
    t = np.array([0.0, 1e-7, 1e-7 + 1e-15, 2e-7, 2e-7 + 1e-15, 1e-6])
    waves = {v: np.full(6, 0.0) for d in devices for v in d["vectors"] if v}
    waves["xdut.g.t1"] = np.array([0, 0, level, level, 0, 0])
    write_raw(raw, t, waves)
    tt, store = stresslib.read_binary_raw(raw)
    rows = stresslib.score_run(tt, store, devices, [], LIMITS)
    return {(r["device"], r["pair"]): r for r in rows if r["class"] == "gate"}


def test_a_5v_device_is_held_to_its_own_limit(tmp_path):
    # 4.4 V on the gate: a 3.3 V device fails, a 5 V device is inside 5.5 V
    thin = _gate_bump(tmp_path, NETLIST, 4.4)
    assert thin[("X0", "Vgb")]["status"] == "fail"
    assert thin[("X0", "Vgb")]["limit_v"] == 3.63
    assert ("X0", "Vgb") not in _gate_bump(tmp_path, THICK, 4.4)
    # 5.9 V is 400 mV over 5.5 V, past the shared one-off peak bound
    thick = _gate_bump(tmp_path, THICK, 5.9)[("X0", "Vgb")]
    assert thick["status"] == "fail" and thick["limit_v"] == 5.5
    assert thick["rows"][0]["peak_over_v"] == pytest.approx(0.4)
    # 5.7 V is 200 mV over: inside the one-off bound, listed as allowance
    near = _gate_bump(tmp_path, THICK, 5.7)[("X0", "Vgb")]
    assert near["status"] == "allowance"
    rep = stresslib.summarise([{**near, "corner": "ff", "deck": "d"}], 1, 2,
                              LIMITS, {})
    assert rep["allowance_only"][0]["limit_v"] == 5.5
    assert rep["allowance_only"][0]["model"] == "nfet_05v0"
    assert rep["classes"]["05v0"]["dc_limit_v"] == 5.5


def test_score_run_stopping_before_its_window_ends_is_a_refusal():
    devices, _ = parsed()
    data = np.zeros((2, 6))
    store = {"data": data, "columns": {}}
    with pytest.raises(CheckError, match="before its"):
        stresslib.score_run(np.array([0.0, 1e-9]), store, devices,
                            [stresslib.Window("w", 0, 1e-6, 1e-6)], LIMITS)


def _sidecar(tmp_path, **deck):
    (tmp_path / "b.cir").write_text("x\n")
    body = {"name": "d", "bench": "b.cir", "corners": ["tt"], **deck}
    side = tmp_path / "top_stress.yaml"
    import yaml
    side.write_text(yaml.safe_dump({"decks": [body]}))
    return side


def test_sidecar_refuses_a_window_of_part_cycles(tmp_path):
    side = _sidecar(tmp_path, repeating=[
        {"name": "w", "start_s": 0.0, "stop_s": 2.5e-7, "period_s": 1e-7}])
    with pytest.raises(CheckError, match="whole number"):
        stresslib.load_sidecar(side)


def test_sidecar_refuses_a_bench_outside_its_folder_and_an_empty_list(tmp_path):
    with pytest.raises(CheckError, match="beside"):
        stresslib.load_sidecar(_sidecar(tmp_path, bench="../b.cir"))
    side = tmp_path / "e.yaml"
    side.write_text("decks: []\n")
    with pytest.raises(CheckError, match="non-empty"):
        stresslib.load_sidecar(side)


def test_with_control_writes_binary_and_refuses_a_control_block():
    bench = "t\n.tran 1n 1u\n.end\n"
    out = stresslib.with_control(bench, "r.raw", ["a", "b"], "b")
    assert "set filetype=binary" in out and "save v(a) v(b)" in out
    assert out.rstrip().endswith(".end") and out.index(".control") < out.rindex(".end")
    with pytest.raises(CheckError, match="control"):
        stresslib.with_control(bench + ".control\n.endc\n", "r", ["a"], "b")
    with pytest.raises(CheckError, match="tran"):
        stresslib.with_control("t\n.end\n", "r", ["a"], "b")


def test_summary_lists_allowance_devices_and_never_a_failing_one():
    common = {"model": "nfet_03v3", "class": "gate", "corner": "c", "deck": "d"}
    row = {"kind": "one_off", "peak_v": 3.7, "peak_over_v": 0.07, "t_peak_s": 1e-6,
           "time_over_s": 1e-7, "time_over_rail_s": 2e-6, "events": 1}
    rows = [
        {**common, "device": "X1", "label": "A", "pair": "Vgs",
         "status": "allowance", "rows": [row], "reasons": []},
        {**common, "device": "X2", "label": "B", "pair": "Vgs",
         "status": "allowance", "rows": [row], "reasons": []},
        {**common, "device": "X2", "label": "B", "pair": "Vgd", "corner": "e",
         "status": "fail", "rows": [row], "reasons": ["x"]},
    ]
    out = stresslib.summarise(rows, 1, 2, LIMITS, {})
    assert [a["device"] for a in out["allowance_only"]] == ["X1"]
    assert out["allowance_only"][0]["peak_v"] == 3.7
    assert out["allowance_only"][0]["time_over_s"] == 1e-7
    assert out["allowance_only"][0]["time_over_rail_s"] == 2e-6
    assert out["devices_failing"] == ["X2"]
    assert "not fitted" in " ".join(out["allowance_is_ours"].split())


BENCH = """* stress {corner} {temp_c} {extracted}
xdut out in vdd 0 top
.tran 1n 1u
.end
"""
TOP = """.subckt top a g vdd vss
X0 a g vss vss nfet_03v3 w=1u l=0.28u
.ends
"""


def stage(tmp_path, monkeypatch, wave, kind_of_run=None):
    ws = tmp_path / "ws"
    (ws / "layout_ref").mkdir(parents=True)
    work = ws / "log" / "pex_sim"
    work.mkdir(parents=True)
    extracted = work / "top.spice"
    extracted.write_text(TOP)
    (ws / "layout_ref" / "b.cir").write_text(BENCH)
    side = ws / "layout_ref" / "top_stress.yaml"
    side.write_text("decks:\n- {name: d, bench: b.cir, corners: [tt]}\n")
    corner = {"name": "tt", "process": "typical", "temp_c": 27}
    monkeypatch.setattr(check_pex_sim.sim_run, "spec_sweep",
                        lambda _ws: ([corner], []))
    monkeypatch.setattr(check_pex_sim, "_named",
                        lambda sweep, name: corner if name == "tt" else None)
    monkeypatch.setattr(check_pex_sim, "corner_tokens", lambda c, v: {
        "corner": "typical", "res_corner": "r", "mim_corner": "m",
        "temp_c": 27, "vdd": "3.3"})

    def fake(bench, cwd, timeout):
        assert "set filetype=binary" in Path(bench).read_text()
        t = np.array([0.0, 1e-7, 1e-7 + 1e-15, 2e-7, 2e-7 + 1e-15, 1e-6])
        write_raw(Path(cwd) / "d__tt.raw", t, {
            "out": np.zeros(6), "in": wave * np.array([0, 0, 1, 1, 0, 0]) + 3.3,
            "vdd": np.full(6, 3.3)})
        return ""

    monkeypatch.setattr(check_pex_sim.layoutlib, "run_ngspice", fake)
    violations: list = []
    facts = check_pex_sim.stress_stage(
        ws, side, "top", work, extracted, TOP, "top", "top", "layout/top.gds",
        "/pdk", 3.3, 60, violations)
    return facts, violations, work


def test_stage_records_an_allowance_pass_and_removes_the_raw(tmp_path, monkeypatch):
    facts, violations, work = stage(tmp_path, monkeypatch, 0.4)
    assert violations == []
    assert {a["pair"] for a in facts["allowance_only"]} >= {"Vgb", "Vgs"}
    assert not list((work / "stress").glob("*.raw"))


def test_stage_turns_a_breach_into_a_named_violation(tmp_path, monkeypatch):
    _, violations, _ = stage(tmp_path, monkeypatch, 0.8)
    assert {v["kind"] for v in violations} == {"device_overstress"}
    assert all("tt / d" in v["msg"] for v in violations)


REAL_BENCH = """* real ngspice, one inverter driven 50 mV over the limit
.include '{pdk}/libs.tech/ngspice/design.spice'
.lib '{pdk}/libs.tech/ngspice/sm141064.spice' {corner}
.include '{extracted}'
.temp {temp_c}
vvdd vdd 0 3.3
vin in 0 pulse(0 3.72 10n 1n 1n 50n 200n)
xdut out in vdd 0 top
.tran 1n 1u
.end
"""
REAL_TOP = """.subckt top a g vdd vss
X0 a g vss vss nfet_03v3 w=1u l=0.28u
X1 a g vdd vdd pfet_03v3 w=2u l=0.28u
.ends
"""


@pytest.mark.slow
def test_stage_reads_a_real_ngspice_raw(tmp_path, monkeypatch):
    """The raw-file names and format are ngspice's: only the tool says."""
    ws = tmp_path / "ws"
    (ws / "layout_ref").mkdir(parents=True)
    work = ws / "log" / "pex_sim"
    work.mkdir(parents=True)
    extracted = work / "top.spice"
    extracted.write_text(REAL_TOP)
    (ws / "layout_ref" / "b.cir").write_text(REAL_BENCH)
    side = ws / "layout_ref" / "top_stress.yaml"
    side.write_text("decks:\n- {name: d, bench: b.cir, corners: [tt], repeating: "
                    "[{name: w, start_s: 2.0e-7, stop_s: 1.0e-6, period_s: 2.0e-7}]}\n")
    corner = {"name": "tt", "process": "typical", "temp_c": 27}
    monkeypatch.setattr(check_pex_sim.sim_run, "spec_sweep",
                        lambda _ws: ([corner], []))
    monkeypatch.setattr(check_pex_sim, "_named", lambda sweep, name: corner)
    monkeypatch.setattr(check_pex_sim, "corner_tokens", lambda c, v: {
        "corner": "typical", "res_corner": "r", "mim_corner": "m",
        "temp_c": 27, "vdd": "3.3"})
    violations: list = []
    facts = check_pex_sim.stress_stage(
        ws, side, "top", work, extracted, REAL_TOP, "top", "top", "layout/top.gds",
        check_pex_sim.layoutlib.pdk_root(), 3.3, 120, violations)
    # the input sits at 3.72 V for 25% of the cycle: over on share, in every
    # gate pair to a rail at 0 V
    assert "X0" in facts["devices_failing"], facts
    assert any("of a cycle" in v["msg"] for v in violations), violations


def test_exponent_read_as_string_is_a_number():
    # PyYAML gives "8e-08" back as a string; the sidecar must still load.
    assert stresslib._number("8e-08", "w period_s") == pytest.approx(8e-08)
    with pytest.raises(CheckError):
        stresslib._number("eighty", "w period_s")


# --- near the one-off bound: the fine-step repeat (ae868's ruling) ---

def near_stage(tmp_path, monkeypatch, coarse, fine=None, deck_extra=""):
    """A stage whose run is `coarse` V over 3.3 V on the gate for 100 ns,
    and `fine` in a run whose .tran was rewritten to the fine step."""
    ws = tmp_path / "ws"
    (ws / "layout_ref").mkdir(parents=True)
    work = ws / "log" / "pex_sim"
    work.mkdir(parents=True)
    extracted = work / "top.spice"
    extracted.write_text(TOP)
    (ws / "layout_ref" / "b.cir").write_text(BENCH)
    side = ws / "layout_ref" / "top_stress.yaml"
    side.write_text("decks:\n- {name: d, bench: b.cir, corners: [tt]"
                    + deck_extra + "}\n")
    corner = {"name": "tt", "process": "typical", "temp_c": 27}
    monkeypatch.setattr(check_pex_sim.sim_run, "spec_sweep",
                        lambda _ws: ([corner], []))
    monkeypatch.setattr(check_pex_sim, "_named",
                        lambda sweep, name: corner if name == "tt" else None)
    monkeypatch.setattr(check_pex_sim, "corner_tokens", lambda c, v: {
        "corner": "typical", "res_corner": "r", "mim_corner": "m",
        "temp_c": 27, "vdd": "3.3"})
    runs = []

    def fake(bench, cwd, timeout):
        text = Path(bench).read_text()
        is_fine = ".tran 1e-11 1u 0 1e-11" in text
        runs.append("fine" if is_fine else "coarse")
        raw = next(l.split()[1] for l in text.splitlines()
                   if l.startswith("write "))
        wave = fine if is_fine else coarse
        t = np.array([0.0, 1e-7, 1e-7 + 1e-15, 2e-7, 2e-7 + 1e-15, 1e-6])
        write_raw(Path(cwd) / raw, t, {
            "out": np.zeros(6), "in": wave * np.array([0, 0, 1, 1, 0, 0]) + 3.3,
            "vdd": np.full(6, 3.3)})
        return ""

    monkeypatch.setattr(check_pex_sim.layoutlib, "run_ngspice", fake)
    violations: list = []
    facts = check_pex_sim.stress_stage(
        ws, side, "top", work, extracted, TOP, "top", "top", "layout/top.gds",
        "/pdk", 3.3, 60, violations)
    return facts, violations, runs


# 3.3 V + this is 3.63 V + the over-limit in the name
OVER_295 = 0.625
OVER_305 = 0.635
OVER_250 = 0.58
OVER_320 = 0.65
OVER_289 = 0.619
OVER_311 = 0.641


def test_limits_carry_the_near_bound_band():
    assert stresslib.load_limits()["gate_oxide"]["one_off"]["near_bound_v"] == 0.010


@pytest.mark.parametrize("coarse", [OVER_295, OVER_305])
def test_a_peak_near_the_bound_without_a_repeat_fails_either_side(
        tmp_path, monkeypatch, coarse):
    facts, violations, runs = near_stage(tmp_path, monkeypatch, coarse)
    assert runs == ["coarse"]
    kinds = {v["kind"] for v in violations}
    assert "stress_needs_fine_repeat" in kinds
    assert all("needs the fine-step repeat" in v["msg"] for v in violations
               if v["kind"] == "stress_needs_fine_repeat")
    assert {n["pair"] for n in facts["needs_fine_repeat"]} >= {"Vgs"}
    assert facts["fine_repeats"] == []


@pytest.mark.parametrize("coarse", [OVER_289, OVER_311])
def test_a_peak_just_outside_the_band_needs_no_repeat(tmp_path, monkeypatch, coarse):
    facts, violations, runs = near_stage(tmp_path, monkeypatch, coarse)
    assert runs == ["coarse"]
    assert "stress_needs_fine_repeat" not in {v["kind"] for v in violations}
    assert facts["needs_fine_repeat"] == []


def test_a_far_peak_with_a_fine_step_declared_runs_once(tmp_path, monkeypatch):
    facts, violations, runs = near_stage(
        tmp_path, monkeypatch, 0.4, deck_extra=", fine_step_s: 1.0e-11")
    assert runs == ["coarse"] and violations == []
    assert facts["fine_repeats"] == []


def test_the_repeat_under_the_bound_passes_and_reports_both_peaks(
        tmp_path, monkeypatch):
    facts, violations, runs = near_stage(
        tmp_path, monkeypatch, OVER_305, OVER_250,
        deck_extra=", fine_step_s: 1.0e-11")
    assert runs == ["coarse", "fine"]
    assert violations == []      # judged by the repeat, not the coarse 305 mV
    (rep,) = facts["fine_repeats"]
    assert rep["step_s"] == 1e-11 and rep["corner"] == "tt"
    vgs = next(d for d in rep["devices"] if d["pair"] == "Vgs")
    assert vgs["coarse_peak_over_v"] == pytest.approx(0.305, abs=1e-6)
    assert vgs["fine_peak_over_v"] == pytest.approx(0.250, abs=1e-6)
    assert facts["needs_fine_repeat"] == []


def test_the_repeat_over_the_bound_fails_as_overstress(tmp_path, monkeypatch):
    facts, violations, runs = near_stage(
        tmp_path, monkeypatch, OVER_295, OVER_320,
        deck_extra=", fine_step_s: 1.0e-11")
    assert runs == ["coarse", "fine"]
    assert {v["kind"] for v in violations} == {"device_overstress"}
    assert "X0" in facts["devices_failing"]


def test_with_step_sets_print_and_largest_step_and_keeps_the_rest():
    out = stresslib.with_step("t\n.tran 1n 3.1u 0 50p uic\n.end\n", 1e-11, "b")
    assert ".tran 1e-11 3.1u 0 1e-11 uic\n" in out
    out = stresslib.with_step("t\n.tran 1n 1u\n.end\n", 1e-11, "b")
    assert ".tran 1e-11 1u 0 1e-11\n" in out


def test_a_fine_step_no_finer_than_the_bench_is_refused():
    with pytest.raises(CheckError, match="not finer"):
        stresslib.with_step("t\n.tran 1n 3u 0 10p\n.end\n", 1e-11, "b")
    # no tmax: ngspice's own largest step is min(tstep, span / 50) = 1 ns
    with pytest.raises(CheckError, match="not finer"):
        stresslib.with_step("t\n.tran 5n 50n\n.end\n", 1e-9, "b")
    assert stresslib.tran_step("t\n.tran 5n 50n\n.end\n", "b") == pytest.approx(1e-9)


def test_sidecar_refuses_a_non_positive_fine_step(tmp_path):
    with pytest.raises(CheckError, match="positive"):
        stresslib.load_sidecar(_sidecar(tmp_path, fine_step_s=0))
    assert stresslib.load_sidecar(_sidecar(tmp_path, fine_step_s="1e-11")
                                  )[0]["fine_step"] == 1e-11


def test_sidecar_watch_entries_are_checked(tmp_path):
    good = {"label": "MN_ST", "pair": "Vgd", "max_v": 3.835, "why": "w",
            "corners": ["tt"]}
    deck = stresslib.load_sidecar(_sidecar(tmp_path, watch=[good]))[0]
    assert deck["watch"] == [{**good, "why": "w"}]
    assert stresslib.load_sidecar(_sidecar(tmp_path))[0]["watch"] == []
    for bad, msg in (({**good, "pair": "Vxy"}, "pair must be"),
                     ({**good, "corners": ["ff"]}, "not all deck corners"),
                     ({k: v for k, v in good.items() if k != "why"}, "needs")):
        with pytest.raises(CheckError, match=msg):
            stresslib.load_sidecar(_sidecar(tmp_path, watch=[bad]))


def test_watch_peaks_take_the_worst_piece_of_a_label():
    t = np.array([0.0, 1e-9, 2e-9])
    # columns: g, d1, d2 ; source/bulk at ground
    data = np.array([[0.0, 0.0, 0.0], [3.0, -0.5, 0.2], [1.0, 0.0, -0.9]])
    store = {"data": data, "columns": {"g": 0, "d1": 1, "d2": 2}}
    devices = [{"label": "XMN_ST", "vectors": ["d1", "g", None, None]},
               {"label": "MN_ST", "vectors": ["d2", "g", None, None]},
               {"label": "MN_OTHER", "vectors": ["d2", "g", None, None]}]
    w = {"label": "mn_st", "pair": "Vgd", "max_v": 3.4, "why": "w",
         "corners": ["tt"]}
    gone = {**w, "label": "MN_GONE"}
    seen, missing = stresslib.watch_peaks(t, store, devices, [w, gone])
    assert seen["pieces"] == 2 and seen["peak_v"] == pytest.approx(3.5)
    assert seen["t_peak_s"] == pytest.approx(1e-9)
    assert missing["pieces"] == 0 and missing["peak_v"] is None


@pytest.mark.parametrize("max_v,label,kind", [
    (3.80, "X0", "stress_watch_over"),
    (4.00, "X0", None),
    (4.00, "XGONE", "stress_watch_missing")])
def test_a_watched_device_is_held_to_its_own_bound(tmp_path, monkeypatch,
                                                   max_v, label, kind):
    # the gate peaks 3.3 + 0.58 = 3.88 V: inside the allowance, so only the
    # watch can fail it
    facts, violations, _ = near_stage(
        tmp_path, monkeypatch, OVER_250,
        deck_extra=f", watch: [{{label: {label}, pair: Vgs, max_v: {max_v}, "
                   "why: margin}]")
    kinds = {v["kind"] for v in violations}
    assert kinds == ({kind} if kind else set())
    (w,) = facts["watched"]
    assert w["corner"] == "tt" and w["deck"] == "d"
    if label == "X0":
        assert w["peak_v"] == pytest.approx(3.88)


# --- disable_sweep: one fixed disable time samples one oscillation phase ---

SWEEP_BENCH = """* stress {corner} {temp_c} {extracted}
* dis {t_dis}
xdut out in vdd 0 top
.tran 1n 1u
.end
"""


def sweep_stage(tmp_path, monkeypatch, bad_phase, sweep_yaml, clean=None):
    """A stage whose run overstresses the gate (0.8 V over) only when the
    bench's disable time falls in `bad_phase` (a (lo, hi) span), as a ring
    stage node with no DC path does at one phase of the ring (issue #563).
    `clean(t_dis)` gives the overshoot outside it (default 0.4 V)."""
    ws = tmp_path / "ws"
    (ws / "layout_ref").mkdir(parents=True)
    work = ws / "log" / "pex_sim"
    work.mkdir(parents=True)
    extracted = work / "top.spice"
    extracted.write_text(TOP)
    (ws / "layout_ref" / "b.cir").write_text(SWEEP_BENCH)
    side = ws / "layout_ref" / "top_stress.yaml"
    side.write_text("decks:\n- {name: d, bench: b.cir, corners: [tt]"
                    + sweep_yaml + "}\n")
    corner = {"name": "tt", "process": "typical", "temp_c": 27}
    monkeypatch.setattr(check_pex_sim.sim_run, "spec_sweep",
                        lambda _ws: ([corner], []))
    monkeypatch.setattr(check_pex_sim, "_named",
                        lambda sweep, name: corner if name == "tt" else None)
    monkeypatch.setattr(check_pex_sim, "corner_tokens", lambda c, v: {
        "corner": "typical", "res_corner": "r", "mim_corner": "m",
        "temp_c": 27, "vdd": "3.3"})
    seen = []

    def fake(bench, cwd, timeout):
        text = Path(bench).read_text()
        t_dis = float(next(l.split()[2] for l in text.splitlines()
                           if l.startswith("* dis ")))
        seen.append(t_dis)
        raw = next(l.split()[1] for l in text.splitlines()
                   if l.startswith("write "))
        wave = (0.8 if bad_phase[0] <= t_dis < bad_phase[1]
                else clean(t_dis) if clean else 0.4)
        t = np.array([0.0, 1e-7, 1e-7 + 1e-15, 2e-7, 2e-7 + 1e-15, 1e-6])
        write_raw(Path(cwd) / raw, t, {
            "out": np.zeros(6), "in": wave * np.array([0, 0, 1, 1, 0, 0]) + 3.3,
            "vdd": np.full(6, 3.3)})
        return ""

    monkeypatch.setattr(check_pex_sim.layoutlib, "run_ngspice", fake)
    violations: list = []
    facts = check_pex_sim.stress_stage(
        ws, side, "top", work, extracted, TOP, "top", "top", "layout/top.gds",
        "/pdk", 3.3, 60, violations)
    return facts, violations, seen


SWEEP = (", disable_sweep: {token: t_dis, start_s: 3.3e-6, period_s: 4.8e-9,"
         " points: 8}")


def test_a_disable_sweep_finds_the_one_bad_phase(tmp_path, monkeypatch):
    # bad only at the 5th of 8 phases (3.3 us + 4 x 0.6 ns)
    bad = (3.3e-6 + 2.3e-9, 3.3e-6 + 2.5e-9)
    facts, violations, seen = sweep_stage(tmp_path, monkeypatch, bad, SWEEP)
    assert len(seen) == 8 + 4          # 8 coarse, 2 fine each side
    assert seen[:8] == pytest.approx(
        [3.3e-6 + k * 0.6e-9 for k in range(8)], rel=1e-9)
    assert all(abs(t - (3.3e-6 + 2.4e-9)) < 0.6e-9 for t in seen[8:])
    assert {v["kind"] for v in violations} == {"device_overstress"}
    assert all("disable 3.3024e-06 s" in v["msg"] for v in violations)
    (sw,) = facts["disable_sweeps"]
    assert sw["worst_disable_s"] == pytest.approx(3.3e-6 + 2.4e-9, rel=1e-9)
    assert sw["worst_over_v"] == pytest.approx(4.1 - 3.63, abs=1e-6)  # gate peak - limit
    assert facts["runs"] == 12


def test_one_fixed_disable_time_would_have_missed_it(tmp_path, monkeypatch):
    """The lesson itself: the same bench at the deck's one fixed time
    (the first phase) scores clean."""
    bad = (3.3e-6 + 2.3e-9, 3.3e-6 + 2.5e-9)
    one = SWEEP.replace("points: 8", "points: 8, fine_each_side: 0")
    facts, violations, seen = sweep_stage(
        tmp_path / "a", monkeypatch, (0, 0), one)
    assert len(seen) == 8 and violations == []
    (sw,) = facts["disable_sweeps"]
    # 0.4 V over 3.3 V peaks 0.07 V past the 3.63 V DC limit: no finding
    # (within the transient allowance), but the run says how far it went
    assert sw["fine_s"] == []
    assert sw["worst_over_v"] == pytest.approx(0.07, abs=1e-6)
    assert sw["worst_margin"] > 0
    _, violations, _ = sweep_stage(tmp_path / "b", monkeypatch, bad, one)
    assert violations


def test_a_bad_window_between_two_clean_coarse_points_is_found(
        tmp_path, monkeypatch):
    """Every coarse run stays under the DC limit, but the one nearest the
    bad window comes closest: the fine pass looks there, not nowhere."""
    t0 = 3.3e-6
    bad = (t0 + 2.55e-9, t0 + 2.65e-9)    # narrower than a 0.6 ns step

    def clean(t_dis):    # under the 3.63 V limit, rising toward the window
        return 0.1 + 0.2 * max(0.0, 1 - abs(t_dis - (t0 + 2.6e-9)) / 1e-9)
    facts, violations, seen = sweep_stage(tmp_path, monkeypatch, bad, SWEEP,
                                          clean)
    assert not any(bad[0] <= t < bad[1] for t in seen[:8])
    assert len(seen) == 12 and any(bad[0] <= t < bad[1] for t in seen[8:])
    assert {v["kind"] for v in violations} == {"device_overstress"}
    assert all("disable 3.3026e-06 s" in v["msg"] for v in violations)
    (sw,) = facts["disable_sweeps"]
    assert sw["worst_disable_s"] == pytest.approx(t0 + 2.6e-9, rel=1e-9)
    assert sw["worst_margin"] > 0 and sw["worst_over_v"] > 0


def test_findings_tell_neighbouring_phases_apart(tmp_path, monkeypatch):
    # 3.3006 and 3.3012 us both read 3.301e-06 at 4 significant figures
    bad = (3.3e-6 + 0.5e-9, 3.3e-6 + 0.7e-9)
    one = SWEEP.replace("points: 8", "points: 8, fine_each_side: 0")
    _, violations, _ = sweep_stage(tmp_path, monkeypatch, bad, one)
    assert violations and all("disable 3.3006e-06 s" in v["msg"]
                              and "3.3012e-06" not in v["msg"]
                              for v in violations)


def test_fine_times_wrap_into_the_swept_period():
    sw = {"start_s": 1.0, "period_s": 8.0, "points": 8, "fine_each_side": 1}
    assert stresslib.sweep_times(sw) == [1.0 + k for k in range(8)]
    # around the first phase the fine point below it wraps to the period's end
    assert stresslib.fine_times(sw, 1.0) == pytest.approx([1.5, 8.5])


def test_sidecar_disable_sweep_is_checked(tmp_path):
    def side(sweep, bench="x {t_dis}\n"):
        s = _sidecar(tmp_path, disable_sweep=sweep)
        (tmp_path / "b.cir").write_text(bench)
        return s
    good = {"token": "t_dis", "start_s": 3.3e-6, "period_s": 4.8e-9}
    deck = stresslib.load_sidecar(side(good))[0]
    assert deck["disable_sweep"] == {**good, "points": 8, "fine_each_side": 2}
    assert stresslib.load_sidecar(_sidecar(tmp_path))[0]["disable_sweep"] is None
    for bad, msg in (({**good, "points": 4}, "at least 8"),
                     ({**good, "token": "1x"}, "needs a token"),
                     ({**good, "period_s": 0}, "positive"),
                     ({**good, "fine_each_side": -1}, "at least 0")):
        with pytest.raises(CheckError, match=msg):
            stresslib.load_sidecar(side(bad))
    with pytest.raises(CheckError, match="never uses"):
        stresslib.load_sidecar(side(good, bench="x\n"))
    with pytest.raises(CheckError, match="already fills"):
        stresslib.load_sidecar(side({**good, "token": "vdd"}, bench="x {vdd}\n"))


def test_run_severity_takes_the_worst_pair():
    found = [{"limit_v": 3.3, "rows": [{"peak_v": 3.7}, {"peak_v": 3.9}]},
             {"limit_v": 5.0, "peak_v": 5.2}]
    assert stresslib.run_severity(found) == pytest.approx(0.6)
    assert stresslib.run_severity([]) is None
