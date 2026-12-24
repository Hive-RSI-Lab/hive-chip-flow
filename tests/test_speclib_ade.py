"""engine/lib/speclib.py's lint_spec_ade: /ade's own spec.yaml shape (docs/
design.md 1.4, 1.5's ade spec_lint row, "### M8."). Hermetic (pure venv:
yaml)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
sys.path.insert(0, str(ENGINE / "lib"))

import speclib  # noqa: E402

GOOD_SPEC = {
    "top": "current_mirror",
    "supply": {"vdd": 3.3},
    "devices": ["xmref", "xmout"],
    "corners": "default",
    "measures": [
        {"name": "iout_ratio", "bounds": {"min": 1.8, "max": 2.2}},
    ],
}


def test_clean_ade_spec_has_no_violations():
    assert speclib.lint_spec_ade(dict(GOOD_SPEC)) == []


def test_missing_top_is_a_violation():
    spec = dict(GOOD_SPEC)
    del spec["top"]
    kinds = {v["kind"] for v in speclib.lint_spec_ade(spec)}
    assert "no_top" in kinds


def test_missing_supply_is_a_violation():
    spec = {**GOOD_SPEC}
    del spec["supply"]
    kinds = {v["kind"] for v in speclib.lint_spec_ade(spec)}
    assert "no_supply" in kinds


def test_supply_vdd_must_be_a_positive_number():
    spec = {**GOOD_SPEC, "supply": {"vdd": -1}}
    kinds = {v["kind"] for v in speclib.lint_spec_ade(spec)}
    assert "no_supply" in kinds

    spec2 = {**GOOD_SPEC, "supply": {"vdd": "3.3"}}
    kinds2 = {v["kind"] for v in speclib.lint_spec_ade(spec2)}
    assert "no_supply" in kinds2


def test_missing_devices_is_a_violation():
    spec = {**GOOD_SPEC, "devices": []}
    kinds = {v["kind"] for v in speclib.lint_spec_ade(spec)}
    assert "no_devices" in kinds


DRIVER = {"refdes": "xd0", "cell": "gf180mcu_fd_sc_mcu7t5v0__buf_20",
          "why": "bit driver the msde split put inside the macro"}


def test_split_devices_allow_a_std_cell_driver_in_devices():
    # the R-2R DAC shakedown's split put buf_20 drivers inside the analog
    # macro; the analog-designer may add exactly these beyond its template
    spec = {**GOOD_SPEC, "devices": ["xmref", "xmout", "xd0"],
            "split_devices": [DRIVER]}
    assert speclib.lint_spec_ade(spec) == []


def test_split_devices_refuse_a_non_std_cell_or_an_undeclared_refdes():
    fet = {**DRIVER, "cell": "nfet_03v3"}  # not a door to arbitrary devices
    spec = {**GOOD_SPEC, "devices": ["xmref", "xmout", "xd0"],
            "split_devices": [fet]}
    msgs = [v["msg"] for v in speclib.lint_spec_ade(spec)
            if v["kind"] == "bad_split_devices"]
    assert len(msgs) == 1 and "not a GF180 standard cell" in msgs[0]

    spec = {**GOOD_SPEC, "split_devices": [DRIVER]}  # xd0 not in devices
    msgs = [v["msg"] for v in speclib.lint_spec_ade(spec)
            if v["kind"] == "bad_split_devices"]
    assert len(msgs) == 1 and "not in 'devices'" in msgs[0]

    spec = {**GOOD_SPEC, "split_devices": [{"refdes": "xd0"}]}
    assert [v["kind"] for v in speclib.lint_spec_ade(spec)] == ["bad_split_devices"]


def test_no_measures_is_a_violation():
    spec = {**GOOD_SPEC, "measures": []}
    kinds = {v["kind"] for v in speclib.lint_spec_ade(spec)}
    assert "no_measures" in kinds


def test_measure_without_bounds_is_the_named_fault():
    # gates.yaml's own fault for ade spec_lint: "a measure without bounds".
    spec = {**GOOD_SPEC, "measures": [{"name": "gain"}]}
    violations = speclib.lint_spec_ade(spec)
    kinds = {v["kind"] for v in violations}
    assert "measure_no_bounds" in kinds
    v = next(v for v in violations if v["kind"] == "measure_no_bounds")
    assert v["refs"] == ["gain"]


def test_measure_with_only_min_or_only_max_is_fine():
    spec = {**GOOD_SPEC, "measures": [{"name": "gain", "bounds": {"min": 1}}]}
    assert speclib.lint_spec_ade(spec) == []


def test_duplicate_measure_name_flagged():
    spec = {**GOOD_SPEC, "measures": [
        {"name": "gain", "bounds": {"min": 1}},
        {"name": "gain", "bounds": {"max": 2}},
    ]}
    kinds = {v["kind"] for v in speclib.lint_spec_ade(spec)}
    assert "measure_dup_name" in kinds


def test_measure_bad_corners_flagged():
    spec = {**GOOD_SPEC, "measures": [
        {"name": "gain", "bounds": {"min": 1}, "corners": "whenever"},
    ]}
    kinds = {v["kind"] for v in speclib.lint_spec_ade(spec)}
    assert "measure_bad_corners" in kinds

    spec2 = {**GOOD_SPEC, "measures": [
        {"name": "gain", "bounds": {"min": 1}, "corners": ["ss", "ff"]},
    ]}
    assert speclib.lint_spec_ade(spec2) == []


def test_measure_bad_severity_flagged():
    spec = {**GOOD_SPEC, "measures": [
        {"name": "gain", "bounds": {"min": 1}, "severity": "meh"},
    ]}
    kinds = {v["kind"] for v in speclib.lint_spec_ade(spec)}
    assert "measure_bad_severity" in kinds


def test_top_level_corners_field_validated():
    spec = {**GOOD_SPEC, "corners": "sometimes"}
    kinds = {v["kind"] for v in speclib.lint_spec_ade(spec)}
    assert "bad_corners" in kinds

    spec2 = {**GOOD_SPEC, "corners": ["tt", "ss"]}
    assert speclib.lint_spec_ade(spec2) == []


def test_mc_block_must_be_a_mapping_when_present():
    spec = {**GOOD_SPEC, "mc": "yes please"}
    kinds = {v["kind"] for v in speclib.lint_spec_ade(spec)}
    assert "mc_not_a_mapping" in kinds

    spec2 = {**GOOD_SPEC, "mc": {"enabled": True, "runs": 20, "yield_min": 0.95}}
    assert speclib.lint_spec_ade(spec2) == []


def test_ade_lint_does_not_require_requirements():
    # unlike vde's lint_spec, an ade spec with no 'requirements' at all is
    # not itself a fault - gates.yaml's ade spec_lint row never asks for it.
    spec = dict(GOOD_SPEC)
    assert "requirements" not in spec
    assert speclib.lint_spec_ade(spec) == []


# --------------------------------------------- lint_measures_vs_bench_bounds
# The bench-writer works in fresh context (docs/design.md 1.3) and writes
# tb/*.bounds.json independently of spec.yaml's own 'measures' list - these
# two declarations of "what gets checked" can drift apart with nothing else
# catching it.

def test_no_bench_bounds_yet_is_not_a_violation():
    # right after spec-writer runs, before any bench-writer step - nothing
    # to reconcile against yet is the ordinary state, not a fault.
    assert speclib.lint_measures_vs_bench_bounds(GOOD_SPEC, {}) == []


def test_matching_spec_and_bench_measures_is_clean():
    bench_bounds = {"mirror_tb.cir": [{"measure": "iout_ratio", "min": 1.8, "max": 2.2}]}
    assert speclib.lint_measures_vs_bench_bounds(GOOD_SPEC, bench_bounds) == []


def test_spec_measure_with_no_bench_bound_is_a_violation():
    # spec.yaml declares 'iout_ratio' but no tb/*.bounds.json sidecar
    # scores it - a requirement nothing actually checks.
    violations = speclib.lint_measures_vs_bench_bounds(GOOD_SPEC, {})
    assert violations == []  # {} means "no benches yet", not this case
    bench_bounds = {"mirror_tb.cir": [{"measure": "some_other_measure", "min": 1}]}
    violations = speclib.lint_measures_vs_bench_bounds(GOOD_SPEC, bench_bounds)
    kinds = {v["kind"] for v in violations}
    assert "measure_no_bench_bound" in kinds
    v = next(v for v in violations if v["kind"] == "measure_no_bench_bound")
    assert v["refs"] == ["iout_ratio"]


def test_bench_bound_with_no_spec_measure_is_a_violation():
    # the reverse: tb/*.bounds.json scores and enforces a measure spec.yaml
    # never declares - an undeclared requirement silently enforced.
    bench_bounds = {"mirror_tb.cir": [
        {"measure": "iout_ratio", "min": 1.8, "max": 2.2},
        {"measure": "extra_measure", "min": 0, "max": 1},
    ]}
    violations = speclib.lint_measures_vs_bench_bounds(GOOD_SPEC, bench_bounds)
    kinds = {v["kind"] for v in violations}
    assert "bench_bound_no_spec_measure" in kinds
    v = next(v for v in violations if v["kind"] == "bench_bound_no_spec_measure")
    assert v["refs"] == ["extra_measure"]


def test_both_directions_can_fire_at_once():
    bench_bounds = {"mirror_tb.cir": [{"measure": "extra_measure", "min": 0, "max": 1}]}
    kinds = {v["kind"] for v in
            speclib.lint_measures_vs_bench_bounds(GOOD_SPEC, bench_bounds)}
    assert kinds == {"measure_no_bench_bound", "bench_bound_no_spec_measure"}


# a bound's `corners` scope must equal its spec measure's own


def _spec_with_corners(corners):
    m = {"name": "fosc", "bounds": {"min": 9e6, "max": 11e6}}
    if corners is not None:
        m["corners"] = corners
    return {**GOOD_SPEC, "measures": [m]}


def _bench(corners):
    b = {"measure": "fosc", "min": 9e6, "max": 11e6}
    if corners is not None:
        b["corners"] = corners
    return {"osc_tb.cir": [b]}


def test_a_sensitivity_is_no_pass_bound_and_changes_no_equality_rule():
    # bench_strength's kill threshold rides on the bound but is not one:
    # spec equality still holds on min/max, and still fails a looser bound
    b = {"measure": "fosc", "min": 9e6, "max": 11e6, "sensitivity": 0.03,
         "sensitivity_abs": 1e5, "sensitivity_unit": "s"}
    assert speclib.lint_measures_vs_bench_bounds(
        _spec_with_corners(None), {"osc_tb.cir": [b]}) == []
    out = speclib.lint_measures_vs_bench_bounds(
        _spec_with_corners(None), {"osc_tb.cir": [{**b, "min": 8e6}]})
    assert [v["kind"] for v in out] == ["bench_bound_value_mismatch"]


def test_bound_corner_scope_matching_spec_is_clean():
    assert speclib.lint_measures_vs_bench_bounds(
        _spec_with_corners(["tt"]), _bench(["tt"])) == []


def test_bound_without_corners_matches_spec_all_or_default():
    for spec_corners in ("all", "default", None):
        assert speclib.lint_measures_vs_bench_bounds(
            _spec_with_corners(spec_corners), _bench(None)) == []
    assert speclib.lint_measures_vs_bench_bounds(
        _spec_with_corners("all"), _bench("all")) == []


def test_bound_narrower_than_spec_is_a_violation():
    # the spec scores fosc everywhere; a tt-only bound would hide ss/ff.
    out = speclib.lint_measures_vs_bench_bounds(
        _spec_with_corners("all"), _bench(["tt"]))
    assert [v["kind"] for v in out] == ["bench_bound_corner_mismatch"]
    assert out[0]["refs"] == ["fosc", "osc_tb.cir"]
    out = speclib.lint_measures_vs_bench_bounds(
        _spec_with_corners(["tt", "ss"]), _bench(["tt"]))
    assert [v["kind"] for v in out] == ["bench_bound_corner_mismatch"]


def test_bound_wider_than_spec_is_a_violation():
    out = speclib.lint_measures_vs_bench_bounds(
        _spec_with_corners(["tt"]), _bench(None))
    assert [v["kind"] for v in out] == ["bench_bound_corner_mismatch"]


# a bound's min/max must equal its spec measure's own bounds


def _bench_bounds(**sides):
    return {"osc_tb.cir": [{"measure": "fosc", **sides}]}


def test_bound_values_matching_spec_are_clean():
    assert speclib.lint_measures_vs_bench_bounds(
        _spec_with_corners(None), _bench_bounds(min=9e6, max=11e6)) == []


def test_bound_looser_than_spec_is_a_violation():
    # spec says fosc >= 9 MHz; a bench scoring >= 8 MHz passes a miss.
    out = speclib.lint_measures_vs_bench_bounds(
        _spec_with_corners(None), _bench_bounds(min=8e6, max=11e6))
    assert [v["kind"] for v in out] == ["bench_bound_value_mismatch"]
    assert out[0]["refs"] == ["fosc", "osc_tb.cir"]
    out = speclib.lint_measures_vs_bench_bounds(
        _spec_with_corners(None), _bench_bounds(min=9e6))
    assert [v["kind"] for v in out] == ["bench_bound_value_mismatch"]


def test_bound_tighter_than_spec_is_a_violation():
    out = speclib.lint_measures_vs_bench_bounds(
        _spec_with_corners(None), _bench_bounds(min=9e6, max=10e6))
    assert [v["kind"] for v in out] == ["bench_bound_value_mismatch"]


def test_erc_nets_reads_power_and_ranges():
    spec = {**GOOD_SPEC, "erc_nets": {"iref_node": {"min": 0, "max": 0.6},
                                      "vhi": {"power": 6}}}
    assert speclib.lint_spec_ade(spec) == []
    assert speclib.erc_nets(spec) == {"iref_node": {"min": 0.0, "max": 0.6},
                                      "vhi": {"power": 6.0}}
    assert speclib.erc_nets(GOOD_SPEC) == {}


def test_malformed_erc_nets_is_a_violation():
    for bad in ({"iout": {"min": 1, "max": 0}}, {"iout": {"max": 3}},
                {"iout": {"power": "3.3"}}, ["iout"], {"iout": {"power": True}}):
        spec = {**GOOD_SPEC, "erc_nets": bad}
        assert speclib.erc_nets(spec) is None, bad
        kinds = {v["kind"] for v in speclib.lint_spec_ade(spec)}
        assert "bad_erc_nets" in kinds, bad


def _sigma_spec(sigma_max, mc=True, **extra):
    m = {"name": "iout_ratio", "bounds": {"min": 1.8, "max": 2.2},
         "sigma_max": sigma_max, **extra}
    spec = {**GOOD_SPEC, "measures": [m]}
    if mc:
        spec["mc"] = {"enabled": True, "yield_min": 0.95}
    return spec


def test_sigma_max_with_mc_on_is_clean():
    assert speclib.lint_spec_ade(_sigma_spec(0.02)) == []


def test_sigma_max_must_be_a_positive_number():
    for bad in (0, -0.01, "0.02", True, float("inf")):
        kinds = {v["kind"] for v in speclib.lint_spec_ade(_sigma_spec(bad))}
        assert "bad_sigma_max" in kinds, bad


def test_sigma_max_without_mc_or_on_a_nominal_measure_is_flagged():
    kinds = {v["kind"] for v in speclib.lint_spec_ade(
        _sigma_spec(0.02, mc=False))}
    assert "sigma_max_no_mc" in kinds
    kinds = {v["kind"] for v in speclib.lint_spec_ade(_sigma_spec(
        0.02, statistical="none", mc_waiver="a nominal decision"))}
    assert "sigma_max_no_mc" in kinds


def test_nominal_only_measures_are_the_statistical_none_ones():
    spec = {**GOOD_SPEC, "measures": [
        {"name": "Vdiff", "bounds": {"min": 2.5}, "statistical": "none",
         "mc_waiver": "nominal"},
        {"name": "vin_offset", "bounds": {"min": -1, "max": 1}}]}
    assert speclib.nominal_only_measures(spec) == {"vdiff"}


# ---- feedback: a loop needs a stability measure (issue #100) ----------------
PM = {"name": "pm_deg", "bounds": {"min": 60}}


def _fb(**kw):
    return {**GOOD_SPEC, "top": "two_stage_miller_ota", **kw}


def _kinds(spec):
    return {v["kind"]: v for v in speclib.lint_spec_ade(spec)}


def test_feedback_with_a_pm_bound_at_every_corner_is_clean():
    assert speclib.lint_spec_ade(_fb(feedback=True,
                                     measures=GOOD_SPEC["measures"] + [PM])) == []
    assert speclib.lint_spec_ade(_fb(feedback=False)) == []


def test_feedback_must_be_a_bool():
    assert "bad_feedback" in _kinds(_fb(feedback="yes"))


def test_a_loop_named_top_without_feedback_is_a_warning():
    v = _kinds(_fb())["feedback_undeclared"]
    assert v["severity"] == "warning"
    assert speclib.lint_spec_ade(dict(GOOD_SPEC)) == []  # current_mirror


def test_feedback_without_a_pm_min_is_the_named_fault():
    assert "feedback_no_stability" in _kinds(_fb(feedback=True))
    only_max = {"name": "pm_deg", "bounds": {"max": 90}}
    assert "feedback_no_stability" in _kinds(
        _fb(feedback=True, measures=[only_max]))


def test_pm_scoped_to_some_corners_or_a_warning_is_flagged():
    k = _kinds(_fb(feedback=True, measures=[{**PM, "corners": ["tt"]}]))
    assert "stability_not_all_corners" in k
    k = _kinds(_fb(feedback=True, measures=[{**PM, "severity": "warning"}]))
    assert "stability_not_error" in k
    assert speclib.lint_spec_ade(
        _fb(feedback=True, measures=[{**PM, "corners": "all"}])) == []


# ---- a PLL bounds its static phase offset (issue #537) -----------------------
SPO = {"name": "spo_ps", "bounds": {"min": -20, "max": 20}}


def _pll(*extra, **kw):
    return {**GOOD_SPEC, "top": "pll_core", "feedback": True,
            "measures": GOOD_SPEC["measures"] + [PM, *extra], **kw}


def test_a_pll_with_no_offset_measure_is_refused_and_told_what_to_add():
    v = _kinds(_pll())
    assert set(v) == {"pll_spo_unbounded"}
    v = v["pll_spo_unbounded"]
    assert v["severity"] == "error"
    for word in ("spo_ps", "'min'", "'max'"):
        assert word in v["msg"]


@pytest.mark.parametrize("name", ["spo", "spo_ps", "static_phase_offset",
                                  "static_phase_offset_ns"])
def test_a_pll_with_two_sided_offset_limits_is_clean(name):
    assert speclib.lint_spec_ade(_pll({**SPO, "name": name})) == []
    assert speclib.lint_spec_ade(
        _pll({**SPO, "name": name, "corners": "all"})) == []


@pytest.mark.parametrize("change, says", [
    ({"bounds": {"max": 20}}, "'min' and 'max'"),
    ({"bounds": {"min": -20}}, "'min' and 'max'"),
    ({"corners": ["tt"]}, "scoped to corners"),
    ({"severity": "warning"}, "severity 'warning'"),
    ({"name": "spot_ps"}, "no measure 'spo'"),
])
def test_a_weaker_offset_limit_is_still_refused(change, says):
    v = _kinds(_pll({**SPO, **change}))
    assert says in v["pll_spo_unbounded"]["msg"]


def test_one_sound_offset_measure_is_enough():
    tt = {"name": "spo_ns", "bounds": {"max": 1}, "corners": ["tt"]}
    assert speclib.lint_spec_ade(_pll(tt, SPO)) == []


def test_a_pll_cannot_leave_the_feedback_key_out_to_skip_the_offset():
    spec = _pll()
    del spec["feedback"]
    v = _kinds(spec)
    assert v["feedback_undeclared"]["severity"] == "warning"
    assert v["pll_spo_unbounded"]["severity"] == "error"
    assert speclib.lint_spec_ade(_pll(feedback=False)) == []


def test_a_malformed_pll_spec_gets_findings_and_no_crash():
    spec = _pll(measures=5)
    del spec["feedback"]
    assert "pll_spo_unbounded" in _kinds(spec)
    huge = {**SPO, "bounds": {"min": -10**400, "max": 10**400}}
    assert speclib._two_sided(huge["bounds"])


@pytest.mark.parametrize("top", ["pllx", "current_mirror", "ldo_core",
                                 "two_stage_miller_ota"])
def test_a_block_that_is_not_a_pll_has_no_offset_finding(top):
    assert speclib.lint_spec_ade(_pll(top=top)) == []


@pytest.mark.parametrize("entry, ok", [
    (None, False),
    ({"max": 20}, False),
    ([{"min": -20, "max": 20}, {"max": 30, "corners": ["ss"]}], False),
    ({"min": -20, "max": 20, "severity": "warning"}, False),
    ({"min": -20, "max": 20}, True),
    ([{"min": -20, "max": 20}, {"min": -30, "max": 30, "corners": ["ss"]}],
     True),
])
def test_a_pll_with_post_layout_bounds_bounds_the_offset_there(entry, ok):
    plb = {"icp_ua": {"min": 12, "max": 30}}
    if entry is not None:
        plb["spo_ps"] = entry
    kinds = _kinds(_pll(SPO, post_layout_bounds=plb))
    assert set(kinds) == (set() if ok else {"pll_spo_not_post_layout"})
