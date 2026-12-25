"""check_cosim's model comparison (#107): the ideal model a bench simulates
against the cell it stands for. The ngspice runs are faked here except in the
tests marked slow."""
import json
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "engine" / "lib"), str(REPO / "engine" / "scripts")]

import check_cosim  # noqa: E402
import modelcheck  # noqa: E402
from checklib import CheckError  # noqa: E402

MODEL = ("* a model\n.subckt rc_ideal in_0 out ret\n.param r=1k\n"
         "r1 in_0 out {r}\nr2 out ret 3k\n.ends rc_ideal\n")
CELL = (".subckt rc_cell out inp vss\nra inp m 400\nrb m out 600\n"
        "rc out vss 3k\n.ends rc_cell\n")
BENCH = """* the comparison bench
.include '{{NETLIST}}'
{{SIZING}}
vin in 0 PULSE(0 {{VDD}} 1u 1n 1n 100u 200u)
xdut in out 0 model_check_dut
cl out 0 1n
.control
set noaskquit
save v(out)
tran 5n 20u
meas tran level find v(out) at=19u
meas tran early find v(out) at=1.5u
echo
echo "  Measurements for Transient Analysis"
echo "level = $&level"
echo "early = $&early"
quit 0
.endc
.end
"""
CONFIG = {"bench": "mc.cir", "cell": "rc_cell",
          "pins": {"inp": "in_0", "vss": "ret"},
          "tolerance": {"level": {"pct": 5},
                        "early": {"pct": 5, "of": "level"}}}
GOOD = {"level": 2.475, "early": 1.2}


def make_ws(tmp_path, cfg=CONFIG, model=MODEL, cell=CELL, kind="ideal"):
    ws = tmp_path / "ws"
    for rel, text in {"tb/ideal.sp": model, "tb/mc.cir": BENCH,
                      "analog/netlist/rc_cell.cir": cell,
                      "analog/spec/spec.yaml":
                          "top: rc_cell\nsupply: {vdd: 3.3}\n"}.items():
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(text, encoding="utf-8")
    meta = {"analog_netlist": "ideal.sp", "analog_kind": kind,
            "model_check": modelcheck.validate_config(cfg, kind, "bench")}
    return ws, meta


def compare(ws, meta):
    found = []
    facts = check_cosim.model_check(ws, ws / "tb", meta, found)
    return facts, found


@pytest.fixture
def fake_sim(monkeypatch):
    """Answers per run label; a cut run reads all zeros unless told."""
    answers, labels = {}, []

    def run(_eda, _name, _text, _bounds, _subs, corner, out_dir, *_a, **_k):
        label = Path(out_dir).name
        labels.append(label)
        ans = answers.get(label, GOOD if label in ("model", "cell")
                          else {"level": 0.0, "early": 0.0})
        errors = ans if isinstance(ans, list) else []
        assert corner["name"] == "tt"
        return {"measures": {} if errors else ans, "engine_errors": errors,
                "violations": [], "returncode": 0,
                "deck": str(Path(out_dir) / "deck.cir")}
    monkeypatch.setattr(check_cosim.sim_run, "run_bench_at_corner", run)
    monkeypatch.setattr(check_cosim.sim_run, "toolchain_root",
                        lambda: Path("/tc"))
    monkeypatch.setattr(check_cosim.sim_run, "build_subs",
                        lambda *a, **k: {})
    answers["labels"] = labels
    return answers


def test_a_model_that_agrees_passes_and_every_port_is_cut(tmp_path, fake_sim):
    facts, found = compare(*make_ws(tmp_path))
    assert found == []
    assert facts["compared"] is True
    assert set(facts["ports_seen"]) == {"in_0", "out", "ret"}
    assert sorted(fake_sim["labels"]) == ["cell", "cut_0", "cut_1", "cut_2",
                                          "model"]


def test_an_undeclared_model_is_refused_before_any_run(tmp_path, fake_sim):
    facts, found = compare(*make_ws(tmp_path, cfg=None))
    assert [v["kind"] for v in found] == ["model_not_compared"]
    assert facts["compared"] is False and fake_sim["labels"] == []


def test_a_model_30_percent_off_its_cell_is_refused(tmp_path, fake_sim):
    fake_sim["model"] = {**GOOD, "level": GOOD["level"] * 1.3}
    _, found = compare(*make_ws(tmp_path))
    assert [(v["kind"], sorted(v["refs"])) for v in found] == [
        ("model_off_cell", ["level", "rc_cell"])]


def test_a_port_the_bench_does_not_see_is_refused(tmp_path, fake_sim):
    fake_sim["cut_2"] = GOOD
    _, found = compare(*make_ws(tmp_path))
    assert [(v["kind"], v["refs"]) for v in found] == [
        ("model_port_unchecked", ["ret"])]
    cfg = {**CONFIG, "unchecked_ports": {"ret": "no current in this model"}}
    facts, found = compare(*make_ws(tmp_path / "b", cfg=cfg))
    assert found == []
    assert facts["unchecked_ports"] == cfg["unchecked_ports"]


@pytest.mark.parametrize("label", ["model", "cell"])
@pytest.mark.parametrize("answer", [["sim_fatal"], {"level": 2.475}])
def test_a_run_with_no_number_is_no_pass(tmp_path, fake_sim, label, answer):
    fake_sim[label] = answer
    facts, found = compare(*make_ws(tmp_path))
    assert [v["kind"] for v in found] == ["model_check_no_result"]
    assert facts["compared"] is False


def test_a_cut_run_that_timed_out_is_not_a_port_seen(tmp_path, fake_sim):
    fake_sim["cut_1"] = ["sim_timeout"]
    _, found = compare(*make_ws(tmp_path))
    assert [v["kind"] for v in found] == ["model_check_no_result"]
    # a cut that will not converge did change the circuit
    fake_sim["cut_1"] = ["sim_fatal"]
    facts, found = compare(*make_ws(tmp_path / "b"))
    assert found == [] and facts["ports_seen"]["out"] == ["early", "level"]


def test_nothing_to_compare_is_a_fact(tmp_path, fake_sim):
    facts, found = compare(*make_ws(tmp_path, cfg=None, kind="transistor"))
    assert found == [] and facts["owed"] is False
    ws, meta = make_ws(tmp_path / "b", cfg=None)
    shutil.rmtree(ws / "analog" / "netlist")
    facts, found = compare(ws, meta)
    assert found == [] and "not compared with any cell" in facts["reason"]
    # declared, and the cell it names is gone: not a pass
    with pytest.raises(CheckError, match="no \\*.cir to compare"):
        ws, meta = make_ws(tmp_path / "c")
        shutil.rmtree(ws / "analog" / "netlist")
        compare(ws, meta)


@pytest.mark.parametrize("change, kind, says", [
    ({}, "transistor", "ideal"),
    ({"tolerance": {}}, "ideal", "tolerance"),
    ({"tolerance": {"level": {"pct": 30}}}, "ideal", "10"),
    ({"tolerance": {"level": {"pct": 0}}}, "ideal", "pct"),
    ({"tolerance": {"level": {"pct": 5, "of": "x"}}}, "ideal", "x"),
    ({"bench": "../mc.cir"}, "ideal", "bench"),
    ({"unchecked_ports": {"ret": ""}}, "ideal", "unchecked_ports"),
    ({"extra": 1}, "ideal", "extra"),
])
def test_a_bad_declaration_is_an_error(change, kind, says):
    with pytest.raises(CheckError, match=says):
        modelcheck.validate_config({**CONFIG, **change}, kind, "bench")


@pytest.mark.parametrize("change, says", [
    ({"cell": "other"}, "no .subckt"),
    ({"pins": {"inp": "in_0"}}, "vss"),
    ({"pins": {"inp": "in_0", "vss": "0"}}, "ret"),
    ({"unchecked_ports": {"nope": "why"}}, "nope"),
])
def test_a_declaration_that_does_not_fit_the_cell(tmp_path, fake_sim, change,
                                                  says):
    with pytest.raises(CheckError, match=says):
        compare(*make_ws(tmp_path, cfg={**CONFIG, **change}))


def test_a_bench_that_does_not_run_the_dut_is_an_error(tmp_path, fake_sim):
    ws, meta = make_ws(tmp_path)
    (ws / "tb/mc.cir").write_text(BENCH.replace("model_check_dut", "rc_cell"),
                                  encoding="utf-8")
    with pytest.raises(CheckError, match="model_check_dut"):
        compare(ws, meta)


def test_the_gate_stops_on_the_comparison_and_reports_it(tmp_path, capsys):
    import faults
    ws = faults.make_scratch_workspace(
        tmp_path, REPO / "corpus" / "msde" / "dac_tile", "msde", "dac_tile",
        block="dac_tile")
    path = ws / "tb" / "cosim_bench.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    del meta["model_check"]
    path.write_text(json.dumps(meta), encoding="utf-8")
    assert check_cosim.main(["--workspace", str(ws)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert [v["kind"] for v in out["violations"]] == ["model_not_compared"]
    assert out["model_check"] == {"owed": True, "compared": False}


# --------------------------------------------------------------------- slow
@pytest.mark.slow
def test_an_rc_model_matches_its_cell_and_a_planted_one_does_not(tmp_path):
    ws, meta = make_ws(tmp_path)
    facts, found = compare(ws, meta)
    assert found == [], found
    # 3.3 V through 1k over 3k, by hand
    assert facts["measures"]["level"]["cell"] == pytest.approx(2.475, rel=1e-4)
    for row in facts["measures"].values():
        assert abs(row["diff"]) <= 1e-6 * abs(row["cell"])
    ws, meta = make_ws(tmp_path / "b", model=MODEL.replace("r=1k", "r=2.4k"))
    _, found = compare(ws, meta)
    assert {v["kind"] for v in found} == {"model_off_cell"}


@pytest.mark.slow
@pytest.mark.parametrize("rung", ["blocks/r2r_dac", "corpus/msde/dac_tile"])
def test_every_shipped_model_agrees_with_its_cell(tmp_path, rung):
    ws = tmp_path / "ws"
    for side in ("tb", "analog"):
        shutil.copytree(REPO / rung / side, ws / side,
                        ignore=shutil.ignore_patterns("layout*", "reports"))
    if not (ws / "analog/spec").is_dir():
        (ws / "analog/spec").mkdir()
        shutil.copy2(ws / "analog/spec.yaml", ws / "analog/spec/spec.yaml")
    facts, found = compare(ws, check_cosim.load_bench_meta(ws / "tb"))
    assert found == [], found
    assert facts["compared"] is True


def test_every_ideal_bench_with_a_cell_declares_its_comparison():
    for path in sorted([*REPO.glob("blocks/*/tb/cosim_bench.json"),
                        *REPO.glob("corpus/msde/*/tb/cosim_bench.json")]):
        meta = json.loads(path.read_text(encoding="utf-8"))
        cells = list((path.parents[1] / "analog/netlist").glob("*.cir"))
        if meta["analog_kind"] == "ideal" and cells:
            assert "model_check" in meta, path
