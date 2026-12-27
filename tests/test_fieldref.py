"""engine/lib/fieldref.py and pex_sim's pex_field_reference_disagree (#702):
magic's couplings against a FasterCap solve of the same layout. The fast
tests use the solve recorded from cross_gds' layout, so the slow test at the
end is the one that shows the recording is what the tools really give."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "engine"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "lib"))

import check_pex_sim  # noqa: E402
import fieldref  # noqa: E402
import gate  # noqa: E402
import layoutlib  # noqa: E402
import yaml  # noqa: E402

KIND = "pex_field_reference_disagree"

# a 10 um metal1 wire under a 10 um metal2 wire (cross_gds): magic's netlist
# and the solve's matrix of it, as the tools wrote them
MAGIC = (".subckt blk a b\nC0 b a 7.21598f\nC1 b w_0_0# 2.32155f\n"
         "C2 a w_0_0# 6.73905f\nCnode0 a w_0_0 6.73905f\n"
         "Cnode1 b w_0_0 2.32155f\n.ends\n")
EXT = 'substrate "w_0_0#" 3250 0 0 0 pw 0 0 10240000 12800\n'
REF = ".subckt blk a b\nr1 a b 1k\n.ends\n"
SOLVED = ("Capacitance matrix is:\nDimension 3 x 3\n"
          "g1_VSUBS  1.34394e-08 -6.45705e-09 -2.24801e-09 \n"
          "g2_a  -6.42694e-09 1.43828e-08 -7.83102e-09 \n"
          "g3_b  -2.19992e-09 -7.8042e-09 1.04416e-08 \n\n")
# the line FasterCap 6.0.7 prints for each conductor whose solve it stops at
# its iteration cap; it then writes the matrix as usual and exits 0 (#766)
GAVE_UP = ("GMRES Iteration: 0 1 2 3 \n"
           "Error: not converging after 64 iterations, norm of the residual "
           "is 0.000, while targeting 0.000\n\n")
CROSSING = "C0 b a 7.21598f"
WRONG = f"C0 b a {7.21598 * 0.4:.5f}f"


def _input(tmp_path, side=32.0):
    """A stand-in for kpex's FasterCap input: one panel `side` um long."""
    lst = tmp_path / "in" / "FasterCap_Input_.lst"
    lst.parent.mkdir(parents=True, exist_ok=True)
    lst.write_text("C p.geo 1 0 0 0\n", encoding="utf-8")
    (lst.parent / "p.geo").write_text(
        f"0 a panel\nT g1 0 0 0 {side} 0 0 0 5 1\n", encoding="utf-8")
    return lst


def _recorded(monkeypatch, tmp_path, text=SOLVED, side=32.0):
    monkeypatch.setattr(fieldref, "export_input",
                        lambda *a, **k: _input(tmp_path, side))

    def solve(lst, log, timeout=None, args=None):
        got = text(args) if callable(text) else text
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(got, encoding="utf-8")
        return got
    monkeypatch.setattr(fieldref, "solve", solve)


def _compare(tmp_path, magic=MAGIC, ref=REF, ext=EXT):
    ext_path = tmp_path / "blk.ext"
    ext_path.write_text(ext, encoding="utf-8")
    return check_pex_sim.field_reference(
        tmp_path, tmp_path / "blk.gds", "blk", "layout/blk.gds", ref, magic,
        ext_path)


def _gate_row():
    rows = yaml.safe_load((ENGINE / "reference" / "gates.yaml").read_text(
        encoding="utf-8"))
    return rows["gates"]["ade"]["pex_sim"]


# ---- the finding -------------------------------------------------------------
def test_a_crossing_magic_reads_right_is_no_finding(tmp_path, monkeypatch):
    _recorded(monkeypatch, tmp_path)
    found, report = _compare(tmp_path)
    assert found == []
    assert report["status"] == "run" and report["substrate"] == "w_0_0"
    assert [r["nets"] for r in report["terms"]] == [
        ["a", "b"], ["a", "w_0_0"], ["b", "w_0_0"]]
    assert report["not_compared"] == []


def test_a_crossing_at_0_4_of_its_c_is_a_finding_on_that_term(
        tmp_path, monkeypatch):
    _recorded(monkeypatch, tmp_path)
    found, _ = _compare(tmp_path, MAGIC.replace(CROSSING, WRONG))
    assert [(v["kind"], v["refs"], v["severity"]) for v in found] == [
        (KIND, ["a", "b"], "warning")]
    assert found[0]["magic_ff"] == pytest.approx(2.88639)
    assert found[0]["field_ff"] == pytest.approx(7.81761)
    assert "171% apart" in found[0]["msg"]


@pytest.mark.parametrize("share,refs", [(0.87, [["a", "b"]]), (0.95, [])],
                         ids=["25% off", "14% off"])
def test_the_tolerance_is_20_percent_of_the_smaller(
        tmp_path, monkeypatch, share, refs):
    _recorded(monkeypatch, tmp_path)
    found, _ = _compare(tmp_path, MAGIC.replace(
        CROSSING, f"C0 b a {7.21598 * share:.5f}f"))
    assert [v["refs"] for v in found] == refs


@pytest.mark.parametrize("name", ["g2_A,A_IN", "g2_a_in,a"])
def test_a_net_with_two_labels_is_compared_under_magics_name(
        tmp_path, monkeypatch, name):
    # kpex joins the labels of a net into one name
    _recorded(monkeypatch, tmp_path, SOLVED.replace("g2_a", name))
    found, report = _compare(tmp_path, MAGIC.replace(CROSSING, WRONG))
    assert [v["refs"] for v in found] == [["a", "b"]]
    assert report["not_compared"] == []


def test_a_net_magic_and_the_solve_both_know_by_two_names_is_not_guessed(
        tmp_path, monkeypatch):
    _recorded(monkeypatch, tmp_path, SOLVED.replace("g2_a", "g2_a,c"))
    found, report = _compare(
        tmp_path, MAGIC.replace(CROSSING, WRONG + "\nC9 c w_0_0 1f"),
        ref=REF.replace("r1 a b 1k", "r1 a c 1k\nr2 c b 1k"))
    assert found == []
    assert {r["net"] for r in report["not_compared"]} == {"a", "c"}


def test_a_net_kpex_joins_through_a_resistor_body_is_not_guessed(
        tmp_path, monkeypatch):
    # kpex reads r1's body as wire and names a and c as one net; magic keeps
    # c apart, with a device on it and none of its C: c is a net of its own,
    # so neither a nor c is judged, the wrong a-b crossing included
    _recorded(monkeypatch, tmp_path, SOLVED.replace("g2_a", "g2_a,c"))
    ref = REF.replace("r1 a b 1k", "r1 a c 1k\nr2 c b 1k")
    device = "\nX9 c c w_0_0 w_0_0 nfet_03v3 w=1u l=1u"
    for crossing in (CROSSING, WRONG):
        found, report = _compare(
            tmp_path, MAGIC.replace(CROSSING, crossing + device), ref=ref)
        assert found == [], report
        assert {r["net"] for r in report["not_compared"]
                if "net" in r} == {"a", "c"}, report


def test_a_crossing_magic_leaves_out_is_a_finding(tmp_path, monkeypatch):
    _recorded(monkeypatch, tmp_path)
    found, _ = _compare(tmp_path, MAGIC.replace(CROSSING + "\n", ""))
    assert [(v["kind"], v["refs"]) for v in found] == [(KIND, ["a", "b"])]
    assert found[0]["magic_ff"] == 0 and "one of them is zero" in found[0]["msg"]


def test_the_whole_gate_reports_the_wrong_crossing_and_still_passes(
        unlaunchable_eda, tmp_path, monkeypatch):
    """Through check_pex_sim itself: magic's netlist has the crossing at 0.4
    of its C, kpex 2.5D says nothing, the bench is met. The finding is in the
    report, and a warning does not fail the gate's row."""
    ws = unlaunchable_eda

    def extracted(work_dir, gds, cell, parasitics):
        p = work_dir / f"{cell}.pex.spice"
        p.write_text(MAGIC.replace(CROSSING, WRONG), encoding="utf-8")
        (work_dir / f"{cell}.ext").write_text(EXT, encoding="utf-8")
        return p, ""

    monkeypatch.setattr(layoutlib, "run_magic_extract", extracted)
    monkeypatch.setattr(check_pex_sim, "extractor_crosscheck",
                        lambda *a, **k: ([], {"stubbed": True}))
    monkeypatch.setattr(
        layoutlib, "run_eda",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, "x = 5.0e-01\n", ""))
    _recorded(monkeypatch, tmp_path)
    out_path = tmp_path / "result.json"
    code = check_pex_sim.main(["--workspace", str(ws), "--no-signoff",
                               "--out", str(out_path)])
    out = json.loads(out_path.read_text(encoding="utf-8"))
    assert [(v["kind"], v["refs"]) for v in out["violations"]] == [
        (KIND, ["a", "b"])], out
    assert code == 1
    assert out["field_reference"]["status"] == "run"
    assert gate.evaluate("pex_sim", _gate_row(), out)["status"] == "pass"


# ---- what is not compared ----------------------------------------------------
def test_a_gates_c_to_the_substrate_is_listed_not_compared(
        tmp_path, monkeypatch):
    # the solve counts the C from the gate to its channel, which is in the
    # device model
    _recorded(monkeypatch, tmp_path)
    magic = MAGIC.replace("C2 a w_0_0# 6.73905f\nCnode0 a w_0_0 6.73905f\n",
                          "X0 b a w_0_0 w_0_0 nfet_03v3 w=1u l=1u\n"
                          "Cnode0 a w_0_0 1f\n")
    found, report = _compare(tmp_path, magic)
    assert found == []
    (row,) = report["not_compared"]
    assert row["nets"] == ["a", "w_0_0"] and "device model" in row["reason"]
    # its C to the net on its own drain is compared, and the message says
    # what the model may already hold of it
    found, _ = _compare(tmp_path, magic.replace(CROSSING, WRONG))
    assert [v["refs"] for v in found] == [["a", "b"]]
    assert "overlap C" in found[0]["msg"]


def test_a_pair_a_capacitor_joins_is_listed_not_compared(
        tmp_path, monkeypatch):
    _recorded(monkeypatch, tmp_path)
    found, report = _compare(tmp_path, MAGIC.replace(
        CROSSING, WRONG + "\nX0 a b cap_mim_2f0_m2m3_noshield c_width=5u "
        "c_length=5u"))
    assert found == []
    rows = {tuple(r["nets"]): r["reason"] for r in report["not_compared"]}
    assert "cap_mim_2f0_m2m3_noshield" in rows["a", "b"]


def test_a_well_net_and_then_the_substrate_are_listed_not_compared(
        tmp_path, monkeypatch):
    # kpex's input has no N-well, so neither the well's net nor, with a well
    # in the block, the substrate has its real C there
    _recorded(monkeypatch, tmp_path)
    found, report = _compare(
        tmp_path, MAGIC.replace(CROSSING, WRONG),
        ext=EXT + 'node "b" 1 10 0 0 nw 5000 300 0 0\n')
    assert found == []
    assert {r["net"] for r in report["not_compared"]} == {"b", "w_0_0"}
    # no pair is left, so nothing was compared: not a pass of the comparison
    assert report["terms"] == [] and report["status"] == "unrun", report
    assert "no pair was compared" in report["reason"]


def test_a_drawn_net_the_solve_has_no_name_for_is_listed(
        tmp_path, monkeypatch):
    _recorded(monkeypatch, tmp_path)
    _, report = _compare(tmp_path, ref=REF.replace(
        "r1 a b 1k", "r1 a c 1k\nr2 c b 1k"))
    (row,) = report["not_compared"]
    assert row["net"] == "c" and "no net of this name" in row["reason"]


# ---- a solve that gives nothing to compare with ------------------------------
def _unrun(tmp_path, reason):
    """The 0.4 crossing is there to be found, and the report says the
    comparison did not run."""
    found, report = _compare(tmp_path, MAGIC.replace(CROSSING, WRONG))
    assert found == []
    assert report["status"] == "unrun" and reason in report["reason"], report
    assert "terms" not in report


@pytest.mark.parametrize("text,reason", [
    ("Iteration number #0\n", "0 capacitance matrices"),
    (SOLVED + SOLVED, "2 capacitance matrices"),
    (SOLVED.rsplit("g3_b", 1)[0], "cut short"),
    (SOLVED.replace("1.04416e-08", "-1.0e-09"), "self C at or below zero on b"),
    (SOLVED.replace("-2.24801e-09", "2.24801e-09"), "positive off-diagonal"),
    (SOLVED.replace("-7.8042e-09", "-5.0e-09"), "36% apart"),
    (SOLVED.replace("1.04416e-08", "8.0e-09"), "more than its self C"),
    (SOLVED.replace("1.04416e-08", "nan"), "not a number"),
    (GAVE_UP + SOLVED, "1 error in its solve, the first: Error: not "
                       "converging after 64 iterations"),
    (GAVE_UP * 3 + SOLVED, "3 errors in its solve"),
    ("Internal error: dielectric subpanels 1f, 2a not coherent in type\n"
     + SOLVED, "the first: Internal error: dielectric subpanels"),
], ids=["no matrix", "two matrices", "cut short", "negative self C",
        "positive coupling", "entries apart", "row excess", "nan",
        "gave up on one conductor", "gave up on all three",
        "internal error"])
def test_a_matrix_no_layout_could_have_is_unrun(tmp_path, monkeypatch, text,
                                                reason):
    _recorded(monkeypatch, tmp_path, text)
    _unrun(tmp_path, reason)


def test_a_fine_solve_that_gave_up_is_unrun(tmp_path, monkeypatch):
    # the coarse solve finished; the figures compared are the fine one's
    _recorded(monkeypatch, tmp_path, lambda args: SOLVED
              if args == fieldref.SOLVE_ARGS else GAVE_UP + SOLVED)
    _unrun(tmp_path, "not converging after 64 iterations")


def test_a_fallback_preconditioner_is_no_error():
    fallback = ("Internal error: number of two-levels preconditioner elements "
                "greater than 128\nReverting to Jacobi preconditioner\n")
    assert fieldref.matrix(fallback + SOLVED) == fieldref.matrix(SOLVED)


def test_a_layout_past_the_checked_mesh_is_unrun_and_not_solved(
        tmp_path, monkeypatch):
    _recorded(monkeypatch, tmp_path, side=70.0)
    monkeypatch.setattr(fieldref, "solve", lambda *a, **k: pytest.fail(
        "solved a layout its mesh was not checked for"))
    _unrun(tmp_path, "the layout is 54.0 um long")


def test_the_meshes_are_the_ones_the_size_limit_was_checked_at():
    # -m0.0001 and -m0.00005 against 3e-5 on a 45.6 um layout (docs/pex.md):
    # change none of them alone
    assert "-m0.0001" in fieldref.SOLVE_ARGS
    assert "-m0.00005" in fieldref.FINE_ARGS
    assert fieldref.MAX_LAYOUT_UM == 46.0


# ---- a pair the solve does not know well enough ------------------------------
# three nets over the substrate: a over b as in SOLVED, and a small net c
# beside both, its two entries with b 20 % apart. fF, row by row.
_THREE = [[10.0, -6.5, -2.2, -1.0],
          [-6.5, 15.5, -7.8, -1.0],
          [-2.2, -7.8, 10.7, -0.5],
          [-1.0, -1.0, -0.4, 2.6]]
_NAMES3 = ["g1_VSUBS", "g2_a", "g3_b", "g4_c"]
MAGIC3 = MAGIC.replace(".ends\n", "C3 c a 1.0f\nC4 c b 0.4f\n"
                       "C5 c w_0_0# 1.0f\nCnode2 c w_0_0 1.0f\n.ends\n"
                       ).replace("blk a b", "blk a b c")
REF3 = ".subckt blk a b c\nr1 a b 1k\nr2 b c 1k\n.ends\n"


def _solved(m, names=_NAMES3):
    rows = "".join(f"{n}  " + " ".join(f"{x * 1e-9:.6e}" for x in row)
                   + " \n" for n, row in zip(names, m))
    return (f"Capacitance matrix is:\nDimension {len(m)} x {len(m)}\n"
            f"{rows}\n")


def _with(m, i, j, x):
    m = [row[:] for row in m]
    m[i][j] = x
    return m


def _row(m, i, share):
    return [[x * share for x in row] if k == i else row[:]
            for k, row in enumerate(m)]


def test_a_pair_whose_entries_are_apart_is_listed_and_the_rest_compared(
        tmp_path, monkeypatch):
    _recorded(monkeypatch, tmp_path, _solved(_THREE))
    found, report = _compare(tmp_path, MAGIC3, ref=REF3)
    assert found == [], report
    rows = {tuple(r["nets"]): r["reason"] for r in report["not_compared"]}
    assert list(rows) == [("b", "c")], report
    assert "20% apart" in rows["b", "c"] and "well enough" in rows["b", "c"]
    # a wrong figure on that pair is not judged, on a kept pair it is
    found, _ = _compare(tmp_path, MAGIC3.replace("C4 c b 0.4f", "C4 c b 4f"),
                        ref=REF3)
    assert found == []
    found, _ = _compare(tmp_path, MAGIC3.replace(CROSSING, WRONG), ref=REF3)
    assert [v["refs"] for v in found] == [["a", "b"]]


def test_a_pair_that_moves_between_the_meshes_is_listed_with_both_figures(
        tmp_path, monkeypatch):
    steady = _with(_THREE, 3, 2, -0.5)
    coarse = _with(_with(steady, 3, 1, -1.3), 1, 3, -1.3)
    _recorded(monkeypatch, tmp_path, lambda args: _solved(
        coarse if args == fieldref.SOLVE_ARGS else steady))
    _, report = _compare(tmp_path, MAGIC3, ref=REF3)
    rows = {tuple(r["nets"]): r["reason"] for r in report["not_compared"]}
    assert "moves 23% between the solve's two meshes (1.3 fF, 1 fF)" in rows[
        "a", "c"], report
    # the compared figure is the fine mesh's
    terms = {tuple(r["nets"]): r for r in report["terms"]}
    assert ("a", "c") not in terms
    assert terms["a", "b"]["field_ff"] == pytest.approx(7.8)


def test_the_substrates_entries_may_differ_but_not_its_figure():
    names = ["vsubs", "a", "b", "c"]
    steady = _with(_THREE, 3, 2, -0.5)
    apart = _with(steady, 0, 1, -5.0)          # 23 % apart, steady
    assert fieldref.judge(names, apart) == []
    assert fieldref.unsteady(names, apart, apart) == ({}, [])
    moved = _with(_with(steady, 0, 3, -1.5), 3, 0, -1.5)
    aside, why = fieldref.unsteady(names, moved, steady)
    pair = frozenset(("c", "vsubs"))
    assert list(aside) == [pair] and why == []
    assert "moves 33%" in aside[pair]


def test_pairs_under_the_floor_are_not_judged():
    names = ["vsubs", "a", "b", "c"]
    tiny = [[x * 0.005 if i != j else x for j, x in enumerate(row)]
            for i, row in enumerate(_THREE)]
    assert fieldref.unsteady(names, tiny, _with(tiny, 3, 2, -0.001)) == (
        {}, [])


def test_a_matrix_with_over_a_third_of_its_pairs_set_aside_is_refused(
        tmp_path, monkeypatch):
    # b-c alone is one of three; a-c as well is two of three
    fine = _with(_THREE, 1, 3, -1.2)
    _recorded(monkeypatch, tmp_path, _solved(fine))
    found, report = _compare(tmp_path, MAGIC3.replace(CROSSING, WRONG),
                             ref=REF3)
    assert found == []
    assert report["status"] == "unrun", report
    assert "2 of its 3 pairs over the floor are set aside, the first c-a" in (
        report["reason"])


@pytest.mark.parametrize("bad,reason", [
    (_with(_THREE, 3, 3, -1.0), "self C at or below zero on c"),
    (_with(_THREE, 1, 2, 0.5), "positive off-diagonal"),
    (_with(_THREE, 3, 3, 1.5), "more than its self C"),
    (_with(_THREE, 2, 2, float("nan")), "not a number"),
    (_with(_THREE, 0, 1, -4.5), "a-vsubs and vsubs-a are 31% apart"),
    # one whole net read at a half, a fifth and a hundredth of its C
    *((_row(_THREE, i, s), f"are {1 - s:.0%} apart") for i, s in
      ((1, 0.5), (2, 0.2), (0, 0.01))),
], ids=["negative self C", "positive coupling", "row excess", "nan",
        "substrate pair apart", "a at 0.5", "b at 0.2", "substrate at 0.01"])
@pytest.mark.parametrize("mesh", ["0.0001", "0.00005"])
def test_a_bad_matrix_at_either_mesh_is_still_refused(
        tmp_path, monkeypatch, bad, reason, mesh):
    _recorded(monkeypatch, tmp_path, lambda args: _solved(
        bad if f"-m{mesh}" in args else _THREE))
    found, report = _compare(tmp_path, MAGIC3.replace(CROSSING, WRONG),
                             ref=REF3)
    assert found == []
    assert report["status"] == "unrun", report
    assert reason in report["reason"]
    if "number" not in reason:
        assert f"at {mesh} is not one" in report["reason"]


@pytest.mark.parametrize("net,share", [(1, 0.5), (2, 0.2), (3, 0.01)])
def test_one_net_wrong_at_both_meshes_is_refused_whole(
        tmp_path, monkeypatch, net, share):
    # the meshes agree with each other, and the net's pairs alone could be
    # set aside; its substrate figure would then be kept, and wrong
    _recorded(monkeypatch, tmp_path, _solved(_row(_THREE, net, share)))
    found, report = _compare(tmp_path, MAGIC3, ref=REF3)
    assert found == [] and report["status"] == "unrun", report
    assert "apart" in report["reason"] and "terms" not in report


def test_the_gap_judge_accepts_keeps_a_substrate_figure_in_tolerance():
    # one entry of a substrate pair may be read MAX_PAIR_GAP too high and the
    # pair kept; the figure compared is the mean of the two, off by this much
    gap = fieldref.MAX_PAIR_GAP
    assert gap / (1 - gap) / 2 < fieldref.kpexlib.TOLERANCE


def test_the_share_set_aside_that_refuses_is_a_third():
    # three nets of four pairs each way: 2 of 6 set aside is kept, 3 is not
    names = ["vsubs", "a", "b", "c", "d"]
    m = [[9.0 if i == j else -1.0 for j in range(5)] for i in range(5)]
    two = _with(_with(m, 2, 1, -0.8), 3, 1, -0.8)
    aside, why = fieldref.unsteady(names, two, two)
    assert len(aside) == 2 and why == []
    three = _with(two, 4, 1, -0.8)
    aside, why = fieldref.unsteady(names, three, three)
    assert len(aside) == 3 and "3 of its 6 pairs" in why[0]


def test_a_pair_that_is_zero_in_the_fine_solve_is_set_aside():
    names = ["vsubs", "a", "b", "c"]
    steady = _with(_THREE, 3, 2, -0.5)
    gone = _with(_with(steady, 3, 2, 0.0), 2, 3, 0.0)
    aside, why = fieldref.unsteady(names, steady, gone)
    assert list(aside) == [frozenset("bc")] and why == []
    assert "moves 100%" in aside[frozenset("bc")]


def test_the_compared_figure_is_the_fine_solves(tmp_path, monkeypatch):
    steady = _with(_THREE, 3, 2, -0.5)
    coarse = _with(_with(steady, 1, 2, -7.4), 2, 1, -7.4)    # 5 %: kept
    _recorded(monkeypatch, tmp_path, lambda args: _solved(
        coarse if args == fieldref.SOLVE_ARGS else steady))
    _, report = _compare(tmp_path, MAGIC3, ref=REF3)
    terms = {tuple(r["nets"]): r for r in report["terms"]}
    assert terms["a", "b"]["field_ff"] == pytest.approx(7.8), report


def test_a_set_aside_pair_is_listed_under_magics_names(tmp_path, monkeypatch):
    # the solve calls the nets VSUBS and "a,a_in", magic w_0_0# and a
    names = ["g1_VSUBS", "g2_a,a_in", "g3_b", "g4_c"]
    steady = _with(_THREE, 3, 2, -0.5)
    coarse = steady
    for i, j, x in ((0, 3, -1.5), (3, 0, -1.5), (1, 3, -1.3), (3, 1, -1.3),
                    (3, 3, 3.4)):
        coarse = _with(coarse, i, j, x)
    _recorded(monkeypatch, tmp_path, lambda args: _solved(
        coarse if args == fieldref.SOLVE_ARGS else steady, names))
    found, report = _compare(
        tmp_path, MAGIC3.replace("C3 c a 1.0f", "C3 c a 4f").replace(
            "C4 c b 0.4f", "C4 c b 0.5f"), ref=REF3)
    rows = {frozenset(r["nets"]): r["reason"] for r in report["not_compared"]}
    assert found == [], report
    assert "moves 23%" in rows[frozenset("ac")]
    assert "moves 33%" in rows[frozenset(("c", report["substrate"]))]


# the drawn net vss is magic's substrate, so a net's C to VSUBS and to vss is
# one pair: 6.5 + 0.3 fF for a, the drawn part's two entries 20 % apart
_MERGED = [[12.0, -6.5, -2.2, -1.0],
           [-6.5, 15.5, -7.8, -0.30],
           [-2.2, -7.8, 10.7, -0.4],
           [-1.0, -0.24, -0.4, 2.6]]


def test_a_pair_is_judged_after_vsubs_is_merged_into_magics_substrate():
    names = ["vsubs", "a", "b", "vss"]
    aside, why = fieldref.unsteady(names, _MERGED, _MERGED, "vss")
    assert aside == {} and why == []
    # without the merge the small drawn part is set aside on its own
    aside, _ = fieldref.unsteady(names, _MERGED, _MERGED)
    assert list(aside) == [frozenset(("a", "vss"))]
    # the merged figure moving is still seen: 6.5 to 5.0 of the VSUBS part
    coarse = _with(_with(_MERGED, 0, 1, -5.0), 1, 0, -5.0)
    aside, _ = fieldref.unsteady(names, coarse, _MERGED, "vss")
    assert list(aside) == [frozenset(("a", "vss"))]


def test_meshes_that_name_the_nets_differently_are_unrun(
        tmp_path, monkeypatch):
    _recorded(monkeypatch, tmp_path, lambda args: _solved(
        _THREE, _NAMES3 if args == fieldref.SOLVE_ARGS
        else [*_NAMES3[:3], "g4_d"]))
    _unrun(tmp_path, "named the nets differently at the two meshes")


def _launcher(tmp_path, monkeypatch, body):
    eda = tmp_path / "eda"
    eda.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    eda.chmod(0o755)
    monkeypatch.setattr(layoutlib, "EDA_BIN", eda)
    monkeypatch.setattr(fieldref, "export_input",
                        lambda *a, **k: _input(tmp_path))
    (tmp_path / "log" / "pex_sim" / "field").mkdir(parents=True)


def test_a_solve_that_does_not_finish_is_unrun(tmp_path, monkeypatch):
    real = fieldref.solve
    _launcher(tmp_path, monkeypatch, "sleep 60\n")
    monkeypatch.setattr(fieldref, "solve", lambda lst, log, args=None: real(
        lst, log, timeout=1, args=args))
    _unrun(tmp_path, "FasterCap did not finish")


def test_a_solver_that_fails_is_unrun_with_its_message(tmp_path, monkeypatch):
    _launcher(tmp_path, monkeypatch, "echo out of memory >&2\nexit 7\n")
    _unrun(tmp_path, "FasterCap exited 7: out of memory")


def test_a_solver_that_gives_up_and_exits_0_is_unrun(tmp_path, monkeypatch):
    log = tmp_path / "gave_up.log"
    log.write_text(GAVE_UP + SOLVED, encoding="utf-8")
    _launcher(tmp_path, monkeypatch, f"cat '{log}'\n")
    _unrun(tmp_path, "not converging after 64 iterations")


def test_the_solvers_swap_files_do_not_outlive_it(tmp_path, monkeypatch):
    _launcher(tmp_path, monkeypatch,
              'touch "$TMPDIR/frc1.tmp"\necho "swap $TMPDIR"\n')
    _unrun(tmp_path, "0 capacitance matrices")
    log = tmp_path / "log" / "pex_sim" / "field" / "fastercap.coarse.log"
    swap = Path(log.read_text(encoding="utf-8").split()[1])
    assert swap.parent == log.parent and not swap.exists()


def test_kpex_writing_no_input_is_unrun(tmp_path, monkeypatch):
    cross_gds(tmp_path / "blk.gds")
    monkeypatch.setattr(
        layoutlib, "run_eda",
        lambda *a, **k: subprocess.CompletedProcess(a, 3, "", "no such step"))
    _unrun(tmp_path, "kpex exited 3 with 0 FasterCap input files: no such step")


@pytest.mark.parametrize("code,writes,reason", [
    (3, True, "kpex exited 3 with 1 FasterCap input files"),
    (0, False, "kpex exited 0 with 0 FasterCap input files"),
], ids=["failed after writing", "wrote nothing over an old run"])
def test_an_input_kpex_did_not_finish_now_is_not_solved(
        tmp_path, monkeypatch, code, writes, reason):
    cross_gds(tmp_path / "blk.gds")
    lst = (tmp_path / "log" / "pex_sim" / "field" / "out" / "blk"
           / "FasterCap_Input_Files" / "blk.lst")
    lst.parent.mkdir(parents=True)
    lst.write_text("an earlier run's\n", encoding="utf-8")

    def kpex(*a, **k):
        if writes:
            lst.parent.mkdir(parents=True, exist_ok=True)
            lst.write_text("half of it\n", encoding="utf-8")
        return subprocess.CompletedProcess(a, code, "", "")
    monkeypatch.setattr(layoutlib, "run_eda", kpex)
    monkeypatch.setattr(fieldref, "solve", lambda *a, **k: pytest.fail(
        "solved an input kpex did not finish"))
    _unrun(tmp_path, reason)


@pytest.mark.parametrize("wide,size", [
    (50, "50.0"), (46.04, "46.1"), (46, None)])
def test_a_layout_too_large_to_solve_does_not_reach_kpex(
        tmp_path, monkeypatch, wide, size):
    cross_gds(tmp_path / "blk.gds", wide)
    ran = []

    def kpex(*a, **k):
        ran.append(a)
        return subprocess.CompletedProcess(a, 3, "", "")
    monkeypatch.setattr(layoutlib, "run_eda", kpex)
    _unrun(tmp_path, f"the layout is {size} um long" if size
           else "kpex exited 3")
    assert bool(ran) == (size is None)


# ---- the real tools ----------------------------------------------------------
def cross_gds(path: Path, wide: float = 16) -> Path:
    """Two 10 um wires crossing at right angles, metal1 `a` under metal2 `b`:
    nearly all of their C is the plate between them, which magic reads right.
    `wide` is the length of `b`."""
    import klayout.db as kdb

    layer = layoutlib.GF180_LAYER
    ly = kdb.Layout()
    ly.dbu = 0.001
    top = ly.create_cell("blk")
    for name, box, label in (("metal1", (3, 0, 13, 16), ("a", 8, 1)),
                             ("metal2", (0, 3, wide, 13), ("b", 1, 8))):
        top.shapes(ly.layer(*layer[name])).insert(kdb.DBox(*box))
        top.shapes(ly.layer(*layoutlib._NET_LABELS[name])).insert(
            kdb.DText(*label))
    ly.write(str(path))
    return path


@pytest.mark.slow
def test_a_real_crossing_agrees_and_at_0_4_of_its_c_is_the_one_finding(
        tmp_path):
    gds = cross_gds(tmp_path / "blk.gds")
    work = tmp_path / "log" / "pex_sim"
    work.mkdir(parents=True)
    netlist, _ = layoutlib.run_magic_extract(work, gds, "blk", parasitics=True)
    magic = netlist.read_text(encoding="utf-8")
    ext = (work / "blk.ext").read_text(encoding="utf-8")
    found, report = _compare(tmp_path, magic, ext=ext)
    assert report["status"] == "run", report
    assert found == [], report
    terms = {tuple(r["nets"]): r for r in report["terms"]}
    assert terms["a", "b"]["off"] < 0.15, terms
    (line,) = [x for x in magic.splitlines()
               if x.startswith("C") and set(x.split()[1:3]) == {"a", "b"}]
    ff = float(line.split()[3].removesuffix("f"))
    planted = " ".join([*line.split()[:3], f"{0.4 * ff:.5f}f"])
    found, _ = _compare(tmp_path, magic.replace(line, planted), ext=ext)
    assert [(v["kind"], v["refs"]) for v in found] == [(KIND, ["a", "b"])]
    assert found[0]["magic_ff"] == pytest.approx(0.4 * ff, rel=1e-3)


@pytest.mark.slow
def test_a_real_solve_stopped_at_its_iteration_cap_is_unrun(tmp_path):
    """Two plates of 4 x 4 panels and a tolerance the solver cannot reach:
    FasterCap itself gives up, and the same input at the usual
    tolerance is a matrix `judge` accepts."""
    for net, z in (("a", 0.0), ("b", 1.0)):
        quads = [f"Q {net} {x} {y} {z} {x + 1} {y} {z} {x + 1} {y + 1} {z} "
                 f"{x} {y + 1} {z}" for x in range(4) for y in range(4)]
        (tmp_path / f"{net}.qui").write_text(
            "\n".join([f"0 {net}", *quads, ""]), encoding="utf-8")
    lst = tmp_path / "t.lst"
    lst.write_text("C a.qui 1 0 0 0\nC b.qui 1 0 0 0\n", encoding="utf-8")
    args = ["-b", "-i", "-v", "-m0.3", "-ap", "-f0.3"]
    names, m = fieldref.matrix(
        fieldref.solve(lst, tmp_path / "good.log", args=args))
    assert names == ["a", "b"] and fieldref.judge(names, m) == []
    text = fieldref.solve(lst, tmp_path / "capped.log",
                          args=[*args, "-t1e-16"])
    assert "Capacitance matrix is:" in text
    with pytest.raises(fieldref.Unrun, match="Error: not converging after"):
        fieldref.matrix(text)
