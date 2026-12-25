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
        code, ans = ans if isinstance(ans, tuple) else (0, ans)
        errors = ans if isinstance(ans, list) else []
        assert corner["name"] == "tt"
        return {"measures": {} if errors else ans, "engine_errors": errors,
                "violations": [], "returncode": code,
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
@pytest.mark.parametrize("answer", [["unknown_model"], {"level": 2.475}])
def test_a_run_with_no_number_is_no_pass(tmp_path, fake_sim, label, answer):
    fake_sim[label] = answer
    facts, found = compare(*make_ws(tmp_path))
    assert [v["kind"] for v in found] == ["model_check_no_result"]
    assert facts["compared"] is False


@pytest.mark.parametrize("answer", [
    ["sim_timeout"], ["unknown_subckt"], ["ngspice_error"], {},
    (137, {}), (137, {"other": 1.0}), (-9, ["timestep_too_small"]),
    (1, {"other": 1.0})])
def test_a_cut_run_that_died_is_not_a_port_seen(tmp_path, fake_sim, answer):
    fake_sim["cut_1"] = answer
    _, found = compare(*make_ws(tmp_path))
    assert [(v["kind"], v["refs"]) for v in found] == [
        ("model_check_no_result", ["the model with port out cut off"])]


@pytest.mark.parametrize("answer", [
    # it will not converge, or it ran and no declared measure found its edge
    (1, ["timestep_too_small"]), {"other": 1.0}])
def test_a_cut_that_changed_the_circuit_is_a_port_seen(tmp_path, fake_sim,
                                                       answer):
    fake_sim["cut_1"] = answer
    facts, found = compare(*make_ws(tmp_path))
    assert found == [] and facts["ports_seen"]["out"] == ["early", "level"]


def test_an_allowance_no_model_could_miss_is_refused(tmp_path, fake_sim):
    # a time held to a share of a voltage, and a measure that never moves
    zeros = {"level": 0.0, "early": 0.0, "t_half": 9e-6, "const": 1000.0}
    good = {**GOOD, "t_half": 3e-7, "const": 1000.0}
    fake_sim.update(model=good, cell=good, cut_0=zeros, cut_1=zeros,
                    cut_2=zeros)
    tol = {**CONFIG["tolerance"], "t_half": {"pct": 5, "of": "level"},
           "const": {"pct": 1}}
    _, found = compare(*make_ws(tmp_path, cfg={**CONFIG, "tolerance": tol}))
    assert [(v["kind"], v["refs"]) for v in found] == [
        ("model_measure_loose", ["t_half"]), ("model_measure_loose", ["const"])]
    # an edge that vanishes under a cut, held to its own value, is a real one
    for cut in ("cut_0", "cut_1", "cut_2"):
        fake_sim[cut] = {"level": 0.0, "early": 0.0}
    tol = {**CONFIG["tolerance"], "t_half": {"pct": 5}}
    _, found = compare(*make_ws(tmp_path / "b",
                                cfg={**CONFIG, "tolerance": tol}))
    assert found == []


def test_a_measure_no_cut_leaves_a_value_says_so(tmp_path, fake_sim):
    good = {**GOOD, "t_half": 3e-7}
    fake_sim.update(model=good, cell=good)
    tol = {**CONFIG["tolerance"], "t_half": {"pct": 5, "of": "level"}}
    _, found = compare(*make_ws(tmp_path, cfg={**CONFIG, "tolerance": tol}))
    assert [v["refs"] for v in found] == [["t_half"]]
    assert "without a value" in str(found[0])


@pytest.mark.parametrize("line, refused", [
    ("meas tran t50 when v(out)=1.2", True),
    (".MEASURE tran T50 when v(out) = 1.2 rise=1", True),
    ("meas tran t50 trig at = 0.0n targ v(out) val=1.2 rise=1", True),
    ("meas tran t50 trig at=1u targ v(out) val=1.2 rise=1", False),
    ("meas tran t50 trig at={0} targ v(out) val=1.2 rise=1", True),
    ("meas tran t50 trig at=0e0 targ v(out) val=1.2 rise=1", True),
    ("meas tran t50 trig at={td} targ v(out) val=1.2 rise=1", False),
    ("meas tran t50 targ v(out) val=1.2 rise=1 trig at=0", True),
    ("meas tran t50 find time when v(out)=1.2", True),
    # the same time under another name, and one with the edge taken off
    ("meas tran tx when v(out)=1.2\nlet t50 = tx", True),
    ("meas tran tx when v(out)=1.2\necho \"t50 = $&tx\"", True),
    ("meas tran tx when v(out)=1.2\nlet t50 = tx*1e6", True),
    ("meas tran tx when v(out)=1.2\nlet t50 = (tx)/1e-6", True),
    ("meas tran tx when v(out)=1.2\nlet t50 = $&tx", True),
    ("meas tran tx when v(out)=1.2\necho \"n = $&n t50 = $&tx\"", True),
    ("meas tran tx when v(out)=1.2\nlet t50 = (tx-10u)*1e6", False),
    ("meas tran t50 when v(out)=1.2\nlet t50 = t50 - 10u", False),
    ("meas tran t50 when v(out)=1.2\nlet d = t50 - 10u\n"
     "echo \"t50 = $&d\"", False),
    ("meas tran t50 trig v(in) val=1 rise=1 targ v(out) val=1.2 rise=1",
     False),
    ("meas tran t50 when v(out)=1.2\n"
     "meas tran t50 trig v(in) val=1 rise=1 targ v(out) val=1.2 rise=1",
     False),
    ("meas tran t50 find v(out) when v(in)=1", False),
    ("meas tran other when v(out)=1.2", False),
])
def test_a_time_counted_from_zero_is_refused(tmp_path, fake_sim, line,
                                             refused):
    good = {**GOOD, "t50": 1.03e-5}
    fake_sim.update(model=good, cell=good)
    ws, meta = make_ws(tmp_path, cfg={**CONFIG, "tolerance": {
        **CONFIG["tolerance"], "t50": {"pct": 5}}})
    (ws / "tb/mc.cir").write_text(BENCH.replace("meas tran level",
                                                f"{line}\nmeas tran level"))
    facts, found = compare(ws, meta)
    assert [(v["kind"], v["refs"]) for v in found] == (
        [("model_measure_loose", ["t50"])] if refused else [])
    assert facts["compared"] is not refused


def test_leaving_every_port_unchecked_proves_nothing(tmp_path, fake_sim):
    why = {"in_0": "x", "OUT": "x", "ret": "x"}
    _, found = compare(*make_ws(tmp_path, cfg={**CONFIG,
                                               "unchecked_ports": why}))
    assert {v["kind"] for v in found} == {"model_measure_loose"}


def test_a_transistor_bench_must_hold_the_cell(tmp_path, fake_sim):
    _, found = compare(*make_ws(tmp_path, cfg=None, kind="transistor"))
    assert [v["kind"] for v in found] == ["model_not_compared"]
    wrap = (".subckt top a b\nxc b a 0 RC_CELL m=1 $ the cell\n.ends\n")
    facts, found = compare(*make_ws(tmp_path / "b", cfg=None, model=wrap,
                                    kind="transistor"))
    assert found == [] and facts["owed"] is False


@pytest.mark.parametrize("bench", [
    # its own ideal .subckt under the cell's name
    ".subckt top a b\nxc b a 0 rc_cell\n.ends\n"
    ".subckt rc_cell inp out vss\nr1 inp out 1k\n.ends\n",
    # a node with the cell's name, and a helper of the cell's file only
    ".subckt top a b\nxc rc_cell a 0 other\n.ends\n",
    ".subckt top a b\nxc a b unit_r\n.ends\n",
])
def test_a_transistor_label_does_not_hide_a_model(tmp_path, fake_sim, bench):
    cell = CELL.replace(".ends", "xu inp out unit_r w = 1\n.ends", 1) + (
        ".subckt unit_r a b\nr1 a b 1k\n.ends\n")
    _, found = compare(*make_ws(tmp_path, cfg=None, model=bench, cell=cell,
                                kind="transistor"))
    assert [v["kind"] for v in found] == ["model_not_compared"]


def test_the_cell_is_the_top_the_spec_names(tmp_path, fake_sim):
    """A wrapper is the cell however many files it goes through, and a helper
    beside the cell or in a file of its own is not."""
    padded = (CELL + ".subckt padded a b\nx1 b a 0 rc_cell\n.ends\n"
              ".subckt spare a b c\nr1 a b 1k\n.ends\n")
    bench = ".subckt top a b\nxc b a 0 {}\n.ends\n"
    for n, (name, kinds) in enumerate([
            ("rc_cell", []), ("padded", []), ("chip", []),
            ("spare", ["model_not_compared"]),
            ("helper", ["model_not_compared"])]):
        ws, meta = make_ws(tmp_path / str(n), cfg=None, cell=padded,
                           model=bench.format(name), kind="transistor")
        (ws / "analog" / "netlist" / "helper.cir").write_text(
            ".subckt helper a b c\nr1 a b 1k\n.ends\n", encoding="utf-8")
        (ws / "analog" / "netlist" / "chip.cir").write_text(
            ".subckt chip a b c\nx1 a b padded\n.ends\n", encoding="utf-8")
        spec = ws / "analog" / "spec" / "spec.yaml"
        spec.parent.mkdir(parents=True, exist_ok=True)
        old = spec.read_text(encoding="utf-8") if spec.is_file() else ""
        assert "top:" not in old or "top: rc_cell" in old
        if "top:" not in old:
            spec.write_text("top: rc_cell\n" + old, encoding="utf-8")
        _, found = compare(ws, meta)
        assert [v["kind"] for v in found] == kinds, name


@pytest.mark.parametrize("note", ["; the pins", "$ the pins"])
def test_a_comment_behind_the_pins_is_no_pin(tmp_path, fake_sim, note):
    def noted(text):
        head, _, rest = text.partition(".subckt")
        pins, _, body = rest.partition("\n")
        return f"{head}.subckt{pins} {note}\n{body}"
    _, found = compare(*make_ws(tmp_path, model=noted(MODEL),
                                cell=noted(CELL)))
    assert found == []


def test_nothing_to_compare_is_a_fact(tmp_path, fake_sim):
    ws, meta = make_ws(tmp_path / "b", cfg=None)
    shutil.rmtree(ws / "analog" / "netlist")
    facts, found = compare(ws, meta)
    assert found == [] and "not compared with any cell" in facts["reason"]
    # declared, and the cell it names is gone: not a pass
    with pytest.raises(CheckError, match="no netlist to compare"):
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
    ({"cell": "other"}, "0 of"),
    ({"model": "other"}, "cannot tell"),
    ({"pins": {"inp": "in_0", "vss": "ret", "out": "ret"}}, "of its own"),
    ({"pins": {"inp": "in_0"}}, "vss"),
    ({"pins": {"inp": "in_0", "vss": "0"}}, "ret"),
    ({"unchecked_ports": {"nope": "why"}}, "nope"),
])
def test_a_declaration_that_does_not_fit_the_cell(tmp_path, fake_sim, change,
                                                  says):
    with pytest.raises(CheckError, match=says):
        compare(*make_ws(tmp_path, cfg={**CONFIG, **change}))


@pytest.mark.parametrize("old, new, says", [
    ("model_check_dut", "rc_cell", "model_check_dut"),
    ("{{VDD}}", "3.3", "VDD"), ("{{SIZING}}", "* {{SIZING}}", "SIZING")])
def test_a_bench_that_runs_another_circuit_is_an_error(tmp_path, fake_sim,
                                                       monkeypatch, old, new,
                                                       says):
    monkeypatch.setattr(check_cosim.sim_run, "load_sizing",
                        lambda _analog: {"w": 1.0})
    ws, meta = make_ws(tmp_path)
    (ws / "tb/mc.cir").write_text(BENCH.replace(old, new), encoding="utf-8")
    with pytest.raises(CheckError, match=says):
        compare(ws, meta)


def test_the_cell_is_found_by_name_in_any_netlist_file(tmp_path, fake_sim):
    ws, meta = make_ws(tmp_path)
    nets = ws / "analog/netlist"
    (nets / "a_first.cir").write_text(".subckt other a\n.ends\n")
    (nets / "rc_cell.cir").rename(nets / "rc_cell.sp")
    facts, found = compare(ws, meta)
    assert found == [] and facts["compared"] is True
    (nets / "copy.spice").write_text(CELL)
    with pytest.raises(CheckError, match="2 of"):
        compare(ws, meta)


def test_a_helper_and_a_comment_are_read_for_what_they_are(tmp_path,
                                                          fake_sim):
    ws, meta = make_ws(tmp_path, model=MODEL + ".subckt spare a\n.ends\n",
                       cfg={**CONFIG, "model": "RC_ideal"})
    (ws / "tb/mc.cir").write_text(BENCH.replace(
        "model_check_dut", "model_check_dut m=1 $ the block"))
    assert compare(ws, meta)[1] == []


def test_a_pin_the_model_lacks_is_tied_as_declared():
    pins = {"en": "supply", "tp": "open", "vss": "0"}
    nodes = modelcheck.cell_nodes(["out", "en", "tp", "vss"], ["out"],
                                  {"pins": pins, "cell": "c"}, "bench")
    text = modelcheck.wrapper(Path("/c.cir"), "cell", nodes, ["out"], 1.8)
    tie = "model_check_dut_tie_"
    assert f"xdut out {tie}1 {tie}2 0 cell" in text
    assert f"vtie_1 {tie}1 0 1.8" in text and f"rtie_2 {tie}2 0 1e12" in text
    # a port of that name is the port
    assert modelcheck.cell_nodes(["en"], ["supply"], {
        "pins": {"en": "supply"}, "cell": "c"}, "bench") == ["supply"]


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
def test_a_broken_cut_deck_proves_no_port(tmp_path, monkeypatch):
    real = modelcheck.wrapper

    def broken(*args, cut=None):
        text = real(*args, cut=cut)
        return text.replace("rc_ideal\nrcut", "nowhere\nrcut") if cut else text
    monkeypatch.setattr(modelcheck, "wrapper", broken)
    _, found = compare(*make_ws(tmp_path))
    assert [v["kind"] for v in found] == ["model_check_no_result"] * 3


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
