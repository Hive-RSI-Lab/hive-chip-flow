"""check_harden.py's signoff metrics (#71), on a run recorded from the PLL's
digital harden: final/metrics.json trimmed to the keys read here, the repair
step's log naming the floating nets, and the last check-antennas report."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "lib"))

import check_harden  # noqa: E402
import speclib  # noqa: E402
from test_check_harden import _fake_run_factory, make_ws  # noqa: E402

RECORDED = REPO / "tests" / "fixtures" / "harden_signoff" / "pll_digital"
LOG = "32-openroad-repairdesignpostgpl/openroad-repairdesignpostgpl.log"
RPT = "48-openroad-checkantennas-1/reports/antenna.rpt"
TOP = "tt_um_x"


@pytest.fixture
def run_dir(tmp_path):
    d = tmp_path / "run"
    shutil.copytree(RECORDED, d)
    return d


def recorded() -> dict:
    return json.loads((RECORDED / "final" / "metrics.json").read_text("utf-8"))


def judge(run_dir, signoff=None, **changes):
    metrics = {**recorded(), **changes}
    table, violations = check_harden.signoff_metrics(
        metrics, signoff or {}, run_dir, TOP)
    return table, violations


def kinds(violations):
    return sorted(v["kind"] for v in violations)


def test_recorded_clean_run_passes(run_dir):
    table, violations = judge(run_dir)
    assert violations == []
    assert all(row["status"] == "ok" for row in table.values())
    # its 2 floating nets are the power nets, named in the step's log
    assert table["timing__drv__floating__nets"]["value"] == 2
    assert table["timing__drv__floating__nets"]["power_nets"] == ["VGND", "VPWR"]


@pytest.mark.parametrize("metric, value, kind", [
    ("antenna__violating__nets", 3, "antenna_violation"),
    ("route__antenna_violation__count", 1, "antenna_violation"),
    ("timing__unannotated_net_filtered__count", 4, "unannotated_net"),
    ("design__power_grid_violation__count", 1, "pdn_violation"),
    ("ir__drop__worst", 0.2, "ir_drop_over_budget"),
])
def test_planted_metric_over_its_limit_is_refused(run_dir, metric, value, kind):
    table, violations = judge(run_dir, **{metric: value})
    assert kinds(violations) == [kind]
    assert violations[0]["severity"] == "error"
    assert violations[0]["metric"] == metric
    assert table[metric]["status"] == "over"


@pytest.mark.parametrize("metric", [
    "antenna__violating__nets", "route__antenna_violation__count",
    "timing__drv__floating__nets", "timing__unannotated_net_filtered__count",
    "design__power_grid_violation__count", "ir__drop__worst",
    "ir__voltage__worst",
])
def test_missing_metric_is_reported_missing_not_zero(run_dir, metric):
    metrics = recorded()
    del metrics[metric]
    table, violations = check_harden.signoff_metrics(metrics, {}, run_dir, TOP)
    assert kinds(violations) == ["signoff_metric_missing"]
    assert violations[0]["metric"] == metric
    row = "ir__drop__worst" if metric == "ir__voltage__worst" else metric
    assert table[row]["status"] == "missing"


@pytest.mark.parametrize("bad", [None, "0", True, float("nan"), float("inf")])
def test_a_value_that_is_no_number_is_missing(run_dir, bad):
    _table, violations = judge(run_dir, antenna__violating__nets=bad)
    assert kinds(violations) == ["signoff_metric_missing"]


def test_ir_budget_is_a_share_of_the_rail_and_the_spec_moves_it(run_dir):
    drop = 3.3 * 0.06 / 0.94  # 6% of the rail, worst + drop
    over = judge(run_dir, ir__drop__worst=drop)
    assert kinds(over[1]) == ["ir_drop_over_budget"]
    assert over[0]["ir__drop__worst"]["limit"] == pytest.approx(0.05 * 3.51, abs=1e-3)
    roomy = judge(run_dir, {"ir_budget_pct": 10}, ir__drop__worst=drop)
    assert roomy[1] == []
    tight = judge(run_dir, {"ir_budget_pct": 0.001})
    assert kinds(tight[1]) == ["ir_drop_over_budget"]


def _name_floating(run_dir, *names):
    (run_dir / LOG).write_text(
        f"[WARNING RSZ-0020] found {len(names)} floating nets.\n"
        + "".join(f" {n}\n" for n in names) + "+ next\n", encoding="utf-8")


def test_a_real_floating_net_is_named_and_refused(run_dir):
    _name_floating(run_dir, "VGND", "VPWR", "lost_wire")
    table, violations = judge(run_dir, timing__drv__floating__nets=3)
    assert kinds(violations) == ["floating_net"]
    assert violations[0]["refs"] == ["lost_wire"]
    assert "VPWR" not in violations[0]["msg"]
    assert table["timing__drv__floating__nets"]["status"] == "over"


def test_a_waiver_must_name_the_net(run_dir):
    _name_floating(run_dir, "VGND", "VPWR", "lost_wire")
    waived = {"floating_nets_waived": {"lost_wire": "spare output, bond-out only"}}
    table, violations = judge(run_dir, waived, timing__drv__floating__nets=3)
    row = table["timing__drv__floating__nets"]
    assert violations == [] and row["waived"] == ["lost_wire"]
    other = {"floating_nets_waived": {"other_wire": "not this net"}}
    table, violations = judge(run_dir, other, timing__drv__floating__nets=3)
    assert kinds(violations) == ["floating_net"]
    assert table["timing__drv__floating__nets"]["unused_waivers"] == ["other_wire"]


def test_a_count_no_log_names_is_refused_even_with_a_waiver(run_dir):
    (run_dir / LOG).unlink()
    waived = {"floating_nets_waived": {"VGND": "x", "VPWR": "y"}}
    _table, violations = judge(run_dir, waived)
    assert kinds(violations) == ["floating_net"]
    assert "no step log" in violations[0]["msg"]


def test_a_log_that_names_too_few_is_refused(run_dir):
    (run_dir / LOG).write_text(
        "[WARNING RSZ-0020] found 2 floating nets.\n VPWR\n+ next\n",
        encoding="utf-8")
    assert kinds(judge(run_dir)[1]) == ["floating_net"]


def test_antenna_finding_names_the_nets_of_the_latest_report(run_dir):
    (run_dir / RPT).write_text(
        "Net: gate_net\n  Pin: u1/A\nNet: other[3]\n", encoding="utf-8")
    _table, violations = judge(run_dir, antenna__violating__nets=2)
    assert violations[0]["refs"] == ["gate_net", "other[3]"]
    assert "gate_net" in violations[0]["msg"]
    assert violations[0]["report"] == RPT


@pytest.mark.parametrize("value", [
    {"ir_budget_pct": 0}, {"ir_budget_pct": 101}, {"ir_budget_pct": True},
    {"ir_budget_pct": "5"}, {"floating_nets_waived": ["x"]},
    {"floating_nets_waived": {"x": ""}}, {"typo": 1}, "nope",
    {"power_budget_mw": 0}, {"power_budget_mw": -1}, {"power_budget_mw": True},
    {"power_budget_mw": "5"}, {"power_budget_mw": None},
    {"power_budget_mw": float("nan")}, {"power_budget_mw": float("inf")},
    {"power_budget_mw": 1e6 + 1}, {"power_budget_mw": 10 ** 400},
])
def test_malformed_harden_signoff_is_refused(tmp_path, monkeypatch, capsys, value):
    assert speclib.harden_signoff({"harden_signoff": value}) is None
    assert any(f["kind"] == "bad_harden_signoff" for f in speclib.lint_spec(
        {"harden_signoff": value}))
    ws = make_ws(tmp_path)
    spec_path = ws / "spec" / "spec.yaml"
    spec = speclib.load_spec(spec_path)
    spec["harden_signoff"] = value
    spec_path.write_text(json.dumps(spec), encoding="utf-8")

    def never(*_a, **_k):
        raise AssertionError("refused too late: the toolchain was called")

    monkeypatch.setattr(check_harden.subprocess, "run", never)
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 2, out
    assert "harden_signoff" in out["remediation"]


# -- the power budget (#435) ------------------------------------------------

def power_report(run_dir, corner, watts, step="57"):
    """A corner's power.rpt as OpenSTA prints it, total last but one."""
    rpt = run_dir / f"{step}-openroad-stapostpnr" / corner / "power.rpt"
    rpt.parent.mkdir(parents=True, exist_ok=True)
    rpt.write_text(
        "Group                  Internal  Switching    Leakage      Total\n"
        "Clock              9.000000e-01 9.000000e-01 9.000000e-01 "
        "9.000000e-01  60.0%\n"
        f"Total              7.000000e-01 8.000000e-01 6.000000e-01 {watts} "
        "100.0%\n                          73.3%      26.7%       0.0%\n",
        encoding="utf-8")
    return str(rpt.relative_to(run_dir))


@pytest.mark.parametrize("budget, found", [
    (1, ["power_over_budget"]), (1.999, ["power_over_budget"]),
    (2, []), (100, [])])
def test_total_power_is_held_to_the_budget(run_dir, budget, found):
    power_report(run_dir, "max_ff_n40C_3v60", "2.000000e-03")
    table, violations = judge(run_dir, {"power_budget_mw": budget},
                              power__total=2e-3)
    assert kinds(violations) == found
    row = table["power__total"]
    assert row["value"] == 2e-3 and row["limit"] == budget / 1000
    assert row["status"] == ("over" if found else "ok")
    for v in violations:
        assert v["severity"] == "error"
        assert v["refs"] == ["power__total"]
        assert "2 mW" in v["msg"] and f"{budget:g} mW budget" in v["msg"]


@pytest.mark.parametrize("value", [None, "2e-3", float("nan"), True, 0, -1.0])
def test_a_budget_without_a_power_number_is_a_finding(run_dir, value):
    power_report(run_dir, "max_ff_n40C_3v60", "1.000000e-06")
    table, violations = judge(run_dir, {"power_budget_mw": 100},
                              power__total=value)
    assert kinds(violations) == ["signoff_metric_missing"]
    assert violations[0]["refs"] == ["power__total"]
    assert table["power__total"]["status"] == "missing"


def test_a_budget_needs_every_signoff_corners_report(run_dir):
    # without them metrics.json keeps an earlier step's lower number
    corners = {f"timing__setup__ws__corner:{c}": 1.0
               for c in ("max_ff_n40C_3v60", "max_ss_125C_3v00")}
    signoff = {"power_budget_mw": 100}
    _table, none = judge(run_dir, signoff, power__total=2e-3)
    assert kinds(none) == ["signoff_metric_missing"]
    power_report(run_dir, "max_ff_n40C_3v60", "2.000000e-03")
    table, one = judge(run_dir, signoff, power__total=2e-3, **corners)
    assert kinds(one) == ["signoff_metric_missing"]
    assert "max_ss_125C_3v00" in one[0]["msg"]
    assert "max_ff_n40C_3v60" not in one[0]["msg"]
    assert table["power__total"]["status"] == "missing"
    power_report(run_dir, "max_ss_125C_3v00", "1.000000e-03")
    assert judge(run_dir, signoff, power__total=2e-3, **corners)[1] == []


def test_no_budget_leaves_power_alone(run_dir):
    power_report(run_dir, "max_ff_n40C_3v60", "9.000000e+00")
    assert judge(run_dir, power__total=9.0) == judge(run_dir)
    assert "power__total" not in judge(run_dir, power__total=9.0)[0]


def test_the_corner_that_draws_most_is_judged(run_dir):
    # metrics.json holds the last STA corner's total, whichever that is
    power_report(run_dir, "nom_tt_025C_3v30", "9.000000e-03", step="9")
    hot = power_report(run_dir, "max_ff_n40C_3v60", "3.000000e-03")
    power_report(run_dir, "max_ss_125C_3v00", "2.000000e-03")
    table, violations = judge(run_dir, {"power_budget_mw": 2.5},
                              power__total=2e-3)
    assert kinds(violations) == ["power_over_budget"]
    assert violations[0]["report"] == hot and hot in violations[0]["msg"]
    assert table["power__total"]["value"] == 3e-3
    assert judge(run_dir, {"power_budget_mw": 3}, power__total=2e-3)[1] == []


def test_the_reports_rounding_never_tips_the_budget(run_dir):
    power_report(run_dir, "max_ff_n40C_3v60", "1.772530e-03")
    table, violations = judge(run_dir, {"power_budget_mw": 1.7725294455885887},
                              power__total=1.7725294455885887e-3)
    assert violations == []
    assert table["power__total"]["source"] == "metrics.json"


@pytest.mark.parametrize("watts", ["nan", "inf", "-", None, "0.000000e+00", "-1.0e-03"])
def test_a_corner_report_without_a_total_is_a_finding(run_dir, watts):
    rpt = power_report(run_dir, "max_ff_n40C_3v60", watts)
    if watts is None:
        (run_dir / rpt).write_text("", encoding="utf-8")
    _table, violations = judge(run_dir, {"power_budget_mw": 100},
                               power__total=2e-3)
    assert kinds(violations) == ["signoff_metric_missing"]
    assert rpt in violations[0]["msg"]


def _flow(metrics, power=None):
    """A librelane stand-in whose run finishes with these metrics (and one
    corner's power.rpt with this total)."""
    def behavior(cwd):
        run_dir = cwd / "runs" / "run"
        shutil.copytree(RECORDED, run_dir, dirs_exist_ok=True)
        if power:
            power_report(run_dir, "max_ff_n40C_3v60", power)
        final = run_dir / "final"
        for fmt in check_harden.EXPECTED_FORMATS:
            if fmt != "metrics.json":
                (final / fmt).mkdir(parents=True, exist_ok=True)
                (final / fmt / f"x.{fmt}").write_text("x", encoding="utf-8")
        (final / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
        (final / "odb").mkdir(parents=True, exist_ok=True)
        (final / "odb" / "tt_um_counter8.odb").write_text("x", encoding="utf-8")
        (run_dir / "flow.log").write_text("Flow complete.\n", encoding="utf-8")
        return subprocess.CompletedProcess(["eda"], 0, stdout="", stderr="")
    return behavior


def _gate(tmp_path, monkeypatch, capsys, metrics):
    ws = make_ws(tmp_path)
    monkeypatch.setattr(check_harden.subprocess, "run",
                        _fake_run_factory(_flow(metrics)))
    code = check_harden.main(["--workspace", str(ws)])
    return code, json.loads(capsys.readouterr().out)


def test_gate_passes_a_recorded_clean_run(tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys, recorded())
    assert code == 0, out
    assert out["signoff_metrics"]["antenna__violating__nets"]["status"] == "ok"


def test_gate_refuses_a_planted_antenna_count(tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys,
                      {**recorded(), "antenna__violating__nets": 3})
    assert code == 1, out
    assert kinds(out["violations"]) == ["antenna_violation"]


def test_gate_reports_missing_metrics_when_metrics_json_is_empty(
        tmp_path, monkeypatch, capsys):
    code, out = _gate(tmp_path, monkeypatch, capsys, {})
    assert code == 1, out
    assert set(kinds(out["violations"])) == {"signoff_metric_missing"}
    assert {r["status"] for r in out["signoff_metrics"].values()} == {"missing"}


def test_a_failed_flow_is_not_judged_on_its_partial_metrics(
        tmp_path, monkeypatch, capsys):
    def behavior(cwd):
        _flow({})(cwd)
        return subprocess.CompletedProcess(["eda"], 1, stdout="", stderr="boom")
    ws = make_ws(tmp_path)
    monkeypatch.setattr(check_harden.subprocess, "run", _fake_run_factory(behavior))
    code = check_harden.main(["--workspace", str(ws)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1, out
    assert kinds(out["violations"]) == ["flow_step_failed"]
    assert out["signoff_metrics"] is None


def test_gate_refuses_a_block_over_its_power_budget(tmp_path, monkeypatch, capsys):
    ws = make_ws(tmp_path)
    spec_path = ws / "spec" / "spec.yaml"
    spec = speclib.load_spec(spec_path)
    metrics = {**recorded(), "power__total": 2e-3}
    found = {}
    for budget in (1, 100):
        spec["harden_signoff"] = {"power_budget_mw": budget}
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        monkeypatch.setattr(check_harden.subprocess, "run",
                            _fake_run_factory(
                                _flow(metrics, "2.000000e-03")))
        code = check_harden.main(["--workspace", str(ws)])
        out = json.loads(capsys.readouterr().out)
        found[budget] = "power_over_budget" in kinds(out["violations"])
        assert "signoff_metric_missing" not in kinds(out["violations"]), out
        assert code == 1 or not found[budget], out
        assert out["signoff_metrics"]["power__total"]["value"] == 2e-3
    assert found == {1: True, 100: False}
