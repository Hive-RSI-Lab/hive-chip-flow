"""correlate.py - lab numbers held to the recorded bands (issue #129).

The fixture is a trimmed copy of the PLL's recorded 31-corner sweep (Kvco and
pump current) and of its tt calibration table."""
import json
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in ("engine/scripts", "engine/lib"):
    sys.path.insert(0, str(REPO / p))
import correlate  # noqa: E402
import design_doc  # noqa: E402
import siliconlib  # noqa: E402

KVCO, ICP = "vco_kvco_mhz_per_v", "icp_up_code00_ua"


@pytest.fixture
def ws(tmp_path):
    shutil.copytree(REPO / "tests/fixtures/silicon", tmp_path / "blk")
    return tmp_path / "blk"


def corners(ws):
    p = ws / "analog/reports/recorded/gate-sim_pvt.json"
    return {r["corner"]: r for r in json.loads(p.read_text())["facts"]["results"]
            if KVCO in r["measures"]}


def point(measure, value, vdd=3.3, temp_c=25, **kw):
    return {"measure": measure, "value": value, "vdd": vdd, "temp_c": temp_c, **kw}


def lab(ws, points, run="r1", **kw):
    d = ws / "silicon" / run
    d.mkdir(parents=True, exist_ok=True)
    (d / "measures.json").write_text(json.dumps(
        {"source": "synthetic", "points": points, **kw}))


def correlated(ws, *extra):
    payload, _ = correlate.run(["--workspace", str(ws), *extra])
    return payload, [v["kind"] for v in payload["violations"]]


def exit_code(ws, capsys):
    rc = correlate.main(["--workspace", str(ws)])
    return rc, json.loads(capsys.readouterr().out)


def test_every_recorded_corner_value_reads_in_band(ws):
    pts = [point(KVCO, r["measures"][KVCO], float(r["vdd"]), r["temp_c"], die=c)
           for c, r in corners(ws).items()]
    lab(ws, pts)
    payload, kinds = correlated(ws)
    assert payload["status"] == "pass" and not kinds
    s = payload["runs"][0]["summary"]
    assert len(pts) == 31
    assert s["matched"] == {"points": 31, "in_band": 31}


def test_kvco_1p3_is_out_at_bench_conditions_though_inside_the_whole_sweep(ws):
    cs = corners(ws)
    k = 1.3 * cs["tt_27c"]["measures"][KVCO]
    every = [r["measures"][KVCO] for r in cs.values()]
    assert min(every) < k < max(every)      # why the band is matched
    lab(ws, [point(KVCO, k, die="1")])
    payload, kinds = correlated(ws)
    row = payload["runs"][0]["rows"][0]
    assert kinds == ["out_of_band"] and row["status"] == "out_of_band_high"
    assert row["basis"] == "matched" and row["vs_typical"] == pytest.approx(1.3)
    assert "silicon" not in payload["violations"][0]["msg"]


def test_low_value_reads_low(ws):
    lab(ws, [point(KVCO, 0.7 * corners(ws)["tt_27c"]["measures"][KVCO])])
    assert correlated(ws)[0]["runs"][0]["rows"][0]["status"] == "out_of_band_low"


@pytest.mark.parametrize("scale", [1.3, 0.8, 1.0])
def test_refit_recovers_a_planted_kvco(ws, scale):
    cal = json.loads((ws / "tb/pll_analog_cal.json").read_text())
    tab = [p for p in cal["vco"]["f_hz_vs_vctrl"] if 1.2 <= p[0] <= 2.2]
    f0 = 100e6
    v0 = siliconlib._crossing(tab, f0, "t")
    pts = [[v + 0.07, f0 + scale * (siliconlib._interp(tab, v) - f0)
            * (1.002 if i % 2 else 0.998)] for i, (v, _) in enumerate(tab)]
    lab(ws, [point(ICP, 19.0)], refit=[
        {"name": "kvco", "cal": "tb/pll_analog_cal.json",
         "table": "vco.f_hz_vs_vctrl", "at_y": f0, "points": pts},
        {"name": "icp", "cal": "tb/pll_analog_cal.json", "key": "icp_up_mid_a",
         "value": 1.1 * cal["icp_up_mid_a"]}])
    before = (ws / "tb/pll_analog_cal.json").read_bytes()
    kvco, icp = correlated(ws)[0]["runs"][0]["refit"]
    assert kvco["lab_over_model"] == pytest.approx(scale, rel=0.05)
    assert kvco["x_lab"] - v0 == pytest.approx(0.07, abs=0.005)
    assert icp["lab_over_model"] == pytest.approx(1.1)
    assert (ws / "tb/pll_analog_cal.json").read_bytes() == before


def test_refit_refuses_too_few_points_and_a_curve_that_never_gets_there(ws, capsys):
    base = {"name": "kvco", "cal": "tb/pll_analog_cal.json",
            "table": "vco.f_hz_vs_vctrl", "at_y": 1e8}
    for pts, why in (([[1.5, 9e7], [1.7, 1.1e8]], "3 needed"),
                     ([[1.0, 3e7], [1.1, 4e7], [1.2, 5e7]], "never reaches")):
        lab(ws, [point(ICP, 19.0)], refit=[{**base, "points": pts}])
        rc, out = exit_code(ws, capsys)
        assert rc == 2 and why in out["remediation"]


def test_unknown_name_is_unpredicted_and_nothing_was_compared(ws, capsys):
    lab(ws, [point("vco_kvco_typo", 90.0)])
    rc, out = exit_code(ws, capsys)
    assert rc == 1
    assert [v["kind"] for v in out["violations"]] == \
        ["unpredicted_measure", "nothing_compared"]


def test_points_that_cannot_be_compared_are_findings(ws):
    good = point(KVCO, 92.0)
    lab(ws, [good, {"measure": KVCO, "value": 92.0}, point(KVCO, 92.0, vdd=1.8),
             point(KVCO, 92.0, temp_c=200)])
    assert correlated(ws)[1] == ["conditions_missing", "outside_sweep",
                                 "outside_sweep"]


def test_conditions_between_corners_fall_back_to_the_whole_sweep(ws):
    lab(ws, [point(KVCO, 92.0, temp_c=75)])
    s = correlated(ws)[0]["runs"][0]["summary"]
    assert s["all_corners"] == {"points": 1, "in_band": 1}
    assert s["matched"]["points"] == 0


def test_a_point_left_out_needs_a_reason_and_stays_listed(ws, capsys):
    lab(ws, [point(KVCO, 92.0), point(KVCO, 300.0, count=False, why="probe slipped")])
    payload, kinds = correlated(ws)
    row = payload["runs"][0]["rows"][1]
    assert not kinds and row["status"] == "not_counted"
    assert row["would_read"] == "out_of_band_high"
    lab(ws, [point(KVCO, 92.0), point(KVCO, 300.0, count=False)])
    rc, out = exit_code(ws, capsys)
    assert rc == 2 and "why" in out["remediation"]


def test_mc_spread_widens_a_matched_band(ws):
    hi = max(r["measures"][KVCO] for c, r in corners(ws).items()
             if c in ("tt_27c", "ss_27c", "ff_27c", "tt_pss", "tt_pff"))
    lab(ws, [point(KVCO, hi + 2)])
    assert correlated(ws)[1] == ["out_of_band"]
    bench = corners(ws)["tt_27c"]["bench"]

    def mc(role="tt", bench=bench, sigma=(hi + 3 - 92.0) / 3):
        (ws / "analog/reports/recorded/gate-mc.json").write_text(json.dumps(
            {"facts": {"groups": [{"role": role, "bench": bench, "stats": {
                KVCO: {"mean": 92.0, "sigma": sigma}}}]}}))
        payload, kinds = correlated(ws)
        return kinds, payload["runs"][0]["rows"][0].get("mc")

    assert mc() == ([], True)
    assert mc(sigma=(hi + 3 - 92.0) / 4) == (["out_of_band"], True)  # 3 sigma
    assert mc(role="ss") == (["out_of_band"], None)
    assert mc(bench="another_tb.cir") == (["out_of_band"], None)
    lab(ws, [point(KVCO, 92.0, temp_c=75)])     # no matched corners, no mc
    assert mc() == ([], None)


@pytest.mark.parametrize("points,why", [
    ([], "no points"),
    ([point(KVCO, float("nan"))], "finite"),
    ([point(KVCO, "92")], "finite"),
    ([point(KVCO, 92.0, vdd="3.3")], "vdd"),
])
def test_unreadable_lab_data_is_refused(ws, capsys, points, why):
    lab(ws, points)
    rc, out = exit_code(ws, capsys)
    assert rc == 2 and why in out["remediation"]


def test_no_lab_run_and_no_record_are_refusals(ws, capsys):
    assert exit_code(ws, capsys)[0] == 2
    lab(ws, [point(KVCO, 92.0)])
    shutil.rmtree(ws / "analog")
    assert exit_code(ws, capsys)[0] == 2


def test_band_file_for_a_circuit_with_no_workspace(ws):
    lab(ws, [point(KVCO, 92.0)])
    rec = json.loads((ws / "analog/reports/recorded/gate-sim_pvt.json").read_text())
    (ws / "band.json").write_text(json.dumps(rec["facts"]))
    payload, _ = correlate.run(["--lab", str(ws / "silicon/r1"),
                                "--band", str(ws / "band.json")])
    assert payload["status"] == "pass"


TRI = [("typical", "typical", 100.0), ("ss", "ss", 80.0), ("ff", "ff", 130.0)]


def banded(tmp_path, rows, value=100.0, vdd=3.3, temp_c=25, **kw):
    """One point against hand-made corners: (process, passive, value[, extra])."""
    d = tmp_path / "lab"
    d.mkdir(exist_ok=True)
    (d / "measures.json").write_text(json.dumps(
        {"source": "synthetic", "points": [point("f", value, vdd, temp_c, **kw)]}))
    (d / "band.json").write_text(json.dumps({"results": [
        {"corner": f"c{i}", "process": p, "passive": q, "vdd": "3.3",
         "temp_c": 25, "measures": {"f": v}, **(x[0] if x else {})}
        for i, (p, q, v, *x) in enumerate(rows)]}))
    payload, _ = correlate.run(["--lab", str(d), "--band", str(d / "band.json")])
    return payload["runs"][0]["rows"][0]


@pytest.mark.parametrize("vdd,temp_c,status", [
    (3.3 * 1.015, 25, "in_band"), (3.3 * 1.03, 25, "outside_sweep"),
    (3.3 * 0.97, 25, "outside_sweep"), (3.3, 34, "in_band"),
    (3.3, 37, "outside_sweep"), (3.3, 13, "outside_sweep")])
def test_how_near_a_corner_the_bench_must_be(tmp_path, vdd, temp_c, status):
    assert banded(tmp_path, TRI, vdd=vdd, temp_c=temp_c)["status"] == status


@pytest.mark.parametrize("rows,basis", [
    (TRI, "matched"), (TRI[:2], "matched"),
    ([TRI[0], ("typical", "ss", 50.0), ("typical", "ff", 200.0)], "all_corners"),
    ([(None, None, 90.0), (None, None, 110.0)], "all_corners")])
def test_a_matched_band_holds_two_process_settings(tmp_path, rows, basis):
    assert banded(tmp_path, rows)["basis"] == basis


def test_typical_is_typical_in_the_passives_too(tmp_path):
    row = banded(tmp_path, [*TRI, ("typical", "ss", 90.0)], 110.0)
    assert row["vs_typical"] == pytest.approx(1.1)


@pytest.mark.parametrize("key", ["bench", "condition"])
def test_two_benches_with_one_name_are_never_pooled(tmp_path, key):
    rows = [(*r, {key: "a"}) for r in TRI] + \
        [(p, q, 10 * v, {key: "b"}) for p, q, v in TRI]
    row = banded(tmp_path, rows, 1000.0)
    assert row["status"] == "ambiguous_bench" and row["recorded_by"] == ["a", "b"]
    assert banded(tmp_path, rows, 1000.0, **{key: "a"})["status"] == "out_of_band_high"
    assert banded(tmp_path, rows, 1000.0, **{key: "b"})["status"] == "in_band"
    assert banded(tmp_path, rows, 1000.0, **{key: "c"})["status"] == "unpredicted_measure"


def test_free_text_conditions_are_said_to_be_unchecked(tmp_path):
    assert banded(tmp_path, TRI, conditions={"N": 4})["conditions_checked"] is False


def test_a_refit_far_from_the_model_is_a_finding(ws):
    cal = json.loads((ws / "tb/pll_analog_cal.json").read_text())["icp_up_mid_a"]
    for scale, extra, kinds in ((1.14, {}, []), (1.16, {}, ["refit_off"]),
                                (5, {}, ["refit_off"]), (-1, {}, ["refit_off"]),
                                (1.16, {"within": 0.2}, []),
                                (1.14, {"within": 0.1}, ["refit_off"])):
        lab(ws, [point(KVCO, 92.0)], refit=[
            {"name": "icp", "cal": "tb/pll_analog_cal.json",
             "key": "icp_up_mid_a", "value": scale * cal, **extra}])
        assert correlated(ws)[1] == kinds, (scale, extra)


def test_refit_uses_only_the_points_near_the_crossing(ws):
    cal = json.loads((ws / "tb/pll_analog_cal.json").read_text())
    tab = [p for p in cal["vco"]["f_hz_vs_vctrl"] if 1.2 <= p[0] <= 2.2]
    v0 = siliconlib._crossing(tab, 1e8, "t")
    pts = [[v, f if abs(v - v0) <= 0.25 else 1e8 + 3 * (f - 1e8)] for v, f in tab]
    assert sum(abs(v - v0) > 0.25 for v, _ in tab) >= 2
    lab(ws, [point(KVCO, 92.0)], refit=[
        {"name": "kvco", "cal": "tb/pll_analog_cal.json",
         "table": "vco.f_hz_vs_vctrl", "at_y": 1e8, "points": pts}])
    fit = correlated(ws)[0]["runs"][0]["refit"][0]
    assert fit["lab_over_model"] == pytest.approx(1.0, abs=0.02)


@pytest.mark.parametrize("entry,why", [
    ("abc", "list of objects"),
    ({"name": "k", "cal": 3, "key": "a", "value": 1}, "`name` and `cal`"),
    ({"name": "k", "cal": "tb/pll_analog_cal.json", "key": 3, "value": 1}, "dotted name"),
    ({"name": "k", "cal": "../out.json", "key": "a", "value": 1}, "outside the workspace"),
    ({"name": "k", "cal": "tb/pll_analog_cal.json", "key": "a", "value": 1,
      "within": 5}, "within")])
def test_a_bad_refit_entry_is_refused(ws, entry, why):
    (ws.parent / "out.json").write_text('{"a": 1}')
    lab(ws, [point(KVCO, 92.0)], refit=[entry])
    with pytest.raises(siliconlib.checklib.CheckError, match=why):
        correlated(ws)


@pytest.mark.parametrize("raw", [b"\xff\xfe\x00", b"[1]", b"{",
                                 b'{"source": "x", "points": [{"measure": "f", "value": '
                                 + b"9" * 400 + b"}]}",
                                 b'{"points": [{"measure": "f", "value": 1}]}'])
def test_a_file_that_is_no_lab_run_is_refused(ws, raw):
    lab(ws, [])
    (ws / "silicon/r1/measures.json").write_bytes(raw)
    with pytest.raises(siliconlib.checklib.CheckError):
        correlated(ws)


@pytest.mark.parametrize("results", [{"a": 1}, ["a"], [{"measures": ["a"]}], []])
def test_a_malformed_band_is_refused(tmp_path, results):
    (tmp_path / "band.json").write_text(json.dumps({"results": results}))
    with pytest.raises(siliconlib.checklib.CheckError):
        siliconlib.band_records(tmp_path / "band.json")


def test_run_picks_one_run_and_all_run_without_it(ws):
    lab(ws, [point(KVCO, 92.0)], run="good")
    lab(ws, [point(KVCO, 300.0)], run="bad")
    assert correlated(ws, "--run", "good")[1] == []
    assert correlated(ws)[1] == ["out_of_band"]


def test_a_cosim_value_is_shown_but_is_no_band(ws):
    (ws / "analog/reports/recorded/gate-cosim.json").write_text(
        json.dumps({"facts": {"measures": {"lock_us": 12.0}}}))
    lab(ws, [point("lock_us", 13.0)])
    payload, kinds = correlated(ws)
    assert "no_band" in kinds
    assert payload["runs"][0]["rows"][0]["predicted"] == 12.0


def test_design_doc_carries_the_comparison(ws):
    assert design_doc.silicon_section(ws) == ""
    lab(ws, [point(KVCO, 300.0, die="4"), point(KVCO, 92.0, die="5")])
    text = design_doc.silicon_section(ws)
    assert "1 of 2 points" in text and "out of band high" in text
    lab(ws, [])
    assert "could not be compared" in design_doc.silicon_section(ws)


def test_a_real_chip_reads_as_it_did_at_the_bench():
    """A measured 8-bit resistor DAC on GF180, against corners simulated from
    its shipped layout by someone who had not seen the numbers. The linearity
    is in band; the zero is not: the scope read 13 mV below ground."""
    d = str(REPO / "tests/fixtures/ttgf0p3_r2r_dac")
    payload, _ = correlate.run(["--lab", d, "--band", f"{d}/band.json"])
    assert [v["refs"] for v in payload["violations"]] == [["zero_mv"], ["fullscale_v"]]


def test_real_rings_run_slower_than_typical():
    """Ring oscillators of 6 V cells at 3.3 V on two GF180 chips, against
    corners simulated from the shipped layout before the numbers were seen.
    The tapped rings run 9.7 to 16% under typical and stay inside the corners.
    The long rings' corners are a fitted line, and the file says which."""
    d = REPO / "tests/fixtures/ttgf0p2_rings"
    payload, _ = correlate.run(["--lab", str(d), "--band", str(d / "band.json")])
    assert [v["refs"] for v in payload["violations"]] == [["f_inv4x5_mhz"]]

    corners = {r["corner"]: r for r in json.loads((d / "band.json").read_text())["results"]}
    typical = corners["typical"]["measures"]
    points = json.loads((d / "measures.json").read_text())["points"]
    tapped = [p for p in points if p["measure"].startswith("f_inv2x")]
    ratios = [p["value"] / typical[p["measure"]] for p in tapped]
    assert len(ratios) == 15
    assert round(min(ratios), 2) == 0.84 and round(max(ratios), 3) == 0.903

    long_rings = {f"f_inv2x{n}_mhz" for n in (33, 41, 49, 65, 97, 161)}
    assert corners["typical"]["extrapolated"] == ["f_inv2x33_mhz"]
    assert set(corners["ss"]["extrapolated"]) == set(corners["ff"]["extrapolated"]) == long_rings
