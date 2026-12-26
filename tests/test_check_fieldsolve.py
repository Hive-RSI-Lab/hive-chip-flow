"""engine/scripts/check_fieldsolve.py: a FasterCap solve made outside the
gate, read from its log. The logs here are the parts of FasterCap 6.0.7's
output the check reads, round a matrix of three or four nets."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "engine" / "scripts"), str(REPO / "engine" / "lib")]

import check_fieldsolve  # noqa: E402
import checklib  # noqa: E402
import fieldref  # noqa: E402

SCRIPT = REPO / "engine" / "scripts" / "check_fieldsolve.py"

GOOD = {("vsubs", "vsubs"): 14.0, ("a", "a"): 14.4, ("b", "b"): 10.4,
        ("vsubs", "a"): -6.4, ("vsubs", "b"): -2.2, ("a", "b"): -7.8}
# `a` cut into a1 and a2: 7 + 9.4 - 2 * 1 = 14.4, and 3 + 3.4 = 6.4 to vsubs
CUT = {("vsubs", "vsubs"): 14.0, ("a1", "a1"): 7.0, ("a2", "a2"): 9.4,
       ("b", "b"): 10.4, ("a1", "a2"): -1.0, ("vsubs", "a1"): -3.0,
       ("vsubs", "a2"): -3.4, ("vsubs", "b"): -2.2, ("a1", "b"): -3.0,
       ("a2", "b"): -4.8}
GAVE_UP = ("Error: not converging after 1000 iterations, norm of the residual "
           "is 0.002, while targeting 0.001\n")


def _log(path, caps, mesh="1e-05", tol="0.01", panels=64, error="",
         refined=None, **moved):
    """`caps` in fF as a FasterCap log; `moved` {"a_b": fF} sets one entry of
    a pair and leaves the other. Half the mesh is twice the panels."""
    nets = list(dict.fromkeys(x for pair in caps for x in pair))
    m = {(a, b): caps.get((a, b), caps.get((b, a))) for a in nets
         for b in nets}
    m.update({tuple(k.split("_")): v for k, v in moved.items()})
    rows = "".join(
        f"g{i + 1}_{a.upper() if a == 'vsubs' else a}  "
        + " ".join(f"{m[a, b] * 1e-9:g}" for b in nets) + " \n"
        for i, a in enumerate(nets))
    path.write_text(
        "Input file: t.lst\nSolution scheme (-g): Collocation, GMRES "
        f"tolerance (-t): {tol}\nMesh refinement (-m): {mesh}\n"
        f"Number of input panels to solver engine: {panels}\n"
        "Number of panels after refinement: "
        f"{refined or round(0.01 / float(mesh))}\n"
        f"GMRES Iteration: 0 1 2 \n{error}\nCapacitance matrix is:\n"
        f"Dimension {len(nets)} x {len(nets)}\n{rows}\n", encoding="utf-8")
    return path


def _run(*args):
    proc = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                          capture_output=True, text=True, timeout=60)
    got = json.loads(proc.stdout)
    assert proc.returncode == {"pass": 0, "violations": 1, "error": 2}[
        got["status"]]
    return got


def _kinds(got):
    assert all(v["severity"] == "error" for v in got["violations"])
    return [(v["kind"], v["module"]) for v in got["violations"]]


@pytest.fixture
def coarser(tmp_path):
    return _log(tmp_path / "coarse.txt", GOOD, mesh="2e-05")


def test_two_solves_that_agree_pass(tmp_path, coarser):
    got = _run("--log", _log(tmp_path / "f", GOOD), "--coarser", coarser)
    assert got["status"] == "pass"
    assert (got["solve"]["mesh"], got["coarser"]["mesh"]) == (1e-5, 2e-5)


@pytest.mark.parametrize("bad", ["log", "coarser"])
def test_a_solve_stopped_at_its_iteration_cap_is_refused(tmp_path, bad):
    logs = {"log": _log(tmp_path / "f", GOOD,
                        error=GAVE_UP * (bad == "log")),
            "coarser": _log(tmp_path / "c", GOOD, mesh="2e-05",
                            error=GAVE_UP * (bad == "coarser"))}
    got = _run("--log", logs["log"], "--coarser", logs["coarser"])
    assert _kinds(got) == [("fieldsolve_not_converged", None)]
    assert got["violations"][0]["file"] == str(logs[bad])
    assert "1000 iterations" in got["violations"][0]["msg"]


def test_a_log_cut_short_is_refused(tmp_path, coarser):
    fine = _log(tmp_path / "f", GOOD)
    text = fine.read_text()
    fine.write_text(text[:text.index("g3_b")])
    got = _run("--log", fine, "--coarser", coarser)
    assert _kinds(got) == [("fieldsolve_not_converged", None)]


@pytest.mark.parametrize("moved, said", [
    ({"b_b": -1.0}, "self C at or below zero on b"),
    ({"a_b": 0.3, "b_a": 0.3}, "positive off-diagonals")])
@pytest.mark.parametrize("totals", [[], ["--totals"]])
def test_a_matrix_no_layout_has_is_refused(tmp_path, moved, said, totals):
    got = _run("--log", _log(tmp_path / "f", GOOD, **moved), "--coarser",
               _log(tmp_path / "c", GOOD, mesh="2e-05", **moved), *totals)
    assert set(_kinds(got)) == {("fieldsolve_unphysical", None)}
    assert said in got["violations"][0]["msg"]


def test_totals_allows_a_pair_apart_only_up_to_a_share_of_self_c(
        tmp_path, coarser):
    # 32 % apart as a pair, 0.7 fF of b's 10.4 fF
    fine = _log(tmp_path / "f", GOOD, vsubs_b=-1.5)
    args = ("--log", fine, "--coarser", coarser)
    assert _kinds(_run(*args)) == [("fieldsolve_unphysical", None),
                                   ("fieldsolve_pair_unsteady", None)]
    assert _run(*args, "--totals")["status"] == "pass"
    _log(fine, GOOD, vsubs_b=-1.1)  # 1.1 fF of it
    got = _run(*args, "--totals")
    assert _kinds(got) == [("fieldsolve_unphysical", None)]
    assert "smaller net's self C" in got["violations"][0]["msg"]


def test_one_solve_alone_is_refused(tmp_path):
    got = _run("--log", _log(tmp_path / "f", GOOD))
    assert _kinds(got) == [("fieldsolve_mesh_unchecked", None)]


def test_a_net_that_moves_with_the_mesh_is_named(tmp_path, coarser):
    fine = _log(tmp_path / "f", {**GOOD, ("a", "a"): 14.4 * 0.97})
    args = ("--log", fine, "--coarser", coarser)
    got = _run(*args)
    assert _kinds(got) == [("fieldsolve_mesh_unsteady", "a")]
    assert got["violations"][0]["move"] == pytest.approx(0.03, abs=1e-3)
    assert _run(*args, "--max-move", "0.04")["status"] == "pass"


@pytest.mark.parametrize("kw", [
    {"mesh": "1e-05"}, {"mesh": "1e-05", "tol": "0.1"}, {"mesh": "5e-06"},
    {"mesh": "1.4e-05"}, {"mesh": "2e-05", "tol": "0.001"},
    {"mesh": "2e-05", "panels": 65}, {"mesh": "2e-05", "refined": 1000}])
def test_a_second_solve_that_says_nothing_of_the_mesh_is_an_error(
        tmp_path, kw):
    got = _run("--log", _log(tmp_path / "f", GOOD), "--coarser",
               _log(tmp_path / "c", GOOD, **kw))
    assert got["status"] == "error" and got["remediation"]


def test_a_coupling_that_is_not_known_is_refused_unless_totals(tmp_path):
    coarse = _log(tmp_path / "c", {**GOOD, ("vsubs", "b"): -1.1},
                  mesh="2e-05")
    args = ("--log", _log(tmp_path / "f", GOOD), "--coarser", coarse)
    got = _run(*args)
    assert _kinds(got) == [("fieldsolve_pair_unsteady", None)]
    assert list(got["violations"][0]["pairs"]) == ["b-vsubs"]
    assert _run(*args, "--totals")["status"] == "pass"


def test_a_pair_whose_two_entries_differ_is_refused(tmp_path, coarser):
    fine = _log(tmp_path / "f", GOOD, a_b=-6.4)  # 18 % apart
    got = _run("--log", fine, "--coarser", coarser)
    assert _kinds(got) == [("fieldsolve_pair_unsteady", None)]


def test_the_order_of_the_nets_does_not_matter(tmp_path):
    turned = dict(reversed(GOOD.items()))
    assert _run("--log", _log(tmp_path / "f", GOOD), "--coarser",
                _log(tmp_path / "c", turned, mesh="2e-05"))["status"] == "pass"


@pytest.mark.parametrize("fine, coarse", [
    ("1e-05", "1.5e-05"), ("2e-05", "3e-05"), ("0.0001", "0.00015")])
def test_a_mesh_just_1_5_times_larger_is_coarser(tmp_path, fine, coarse):
    assert _run("--log", _log(tmp_path / "f", GOOD, mesh=fine, refined=1000),
                "--coarser", _log(tmp_path / "c", GOOD, mesh=coarse,
                                  refined=600))["status"] == "pass"


def test_two_runs_in_one_log_are_an_error(tmp_path, coarser):
    fine = _log(tmp_path / "f", GOOD)
    text = fine.read_text()
    fine.write_text(text[:text.index("GMRES It")] + text)
    assert "2 FasterCap runs" in _run("--log", fine, "--coarser",
                                      coarser)["remediation"]


def test_an_input_not_in_um_is_an_error(tmp_path):
    tiny = {k: v * 1e-6 for k, v in GOOD.items()}
    got = _run("--log", _log(tmp_path / "f", tiny), "--coarser",
               _log(tmp_path / "c", tiny, mesh="2e-05"))
    assert "in um" in got["remediation"]


def test_other_nets_and_other_files_are_errors(tmp_path, coarser):
    fine = _log(tmp_path / "f", CUT)
    assert "different nets" in _run("--log", fine, "--coarser",
                                    coarser)["remediation"]
    fine.write_text("not a log\n")
    assert "whole output" in _run("--log", fine)["remediation"]
    assert "cannot read" in _run("--log", tmp_path / "none")["remediation"]


def _split(tmp_path, cut, whole=GOOD, split="a=a1,a2", rails="VSUBS", **kw):
    return _run("--log", _log(tmp_path / "cut", cut),
                "--coarser", _log(tmp_path / "c", cut, mesh="2e-05"),
                "--unsplit", _log(tmp_path / "whole", whole, **kw),
                "--split", split, "--rails", rails)


def test_pieces_that_add_up_pass(tmp_path):
    assert _split(tmp_path, CUT)["status"] == "pass"


def test_pieces_that_do_not_add_up_are_refused(tmp_path):
    # the pieces' C to the substrate alone: 5.6 fF, the whole net's 6.4
    got = _split(tmp_path, {**CUT, ("vsubs", "a2"): -2.6})
    assert _kinds(got) == [("fieldsolve_split_sum", "a")]
    assert "C to the rails" in got["violations"][0]["msg"]
    # the total alone: 15.4 fF for 14.4
    got = _split(tmp_path, {**CUT, ("a1", "a1"): 8.0})
    assert _kinds(got) == [("fieldsolve_split_sum", "a")]
    assert "total C" in got["violations"][0]["msg"]


def test_a_piece_whose_c_to_the_rails_moves_is_refused(tmp_path):
    # with --totals too: the pieces' C to the rails are couplings
    moved = {**CUT, ("vsubs", "a1"): -2.4, ("vsubs", "a2"): -4.0}
    got = _run("--log", _log(tmp_path / "cut", CUT), "--totals",
               "--coarser", _log(tmp_path / "c", moved, mesh="2e-05"),
               "--unsplit", _log(tmp_path / "whole", GOOD),
               "--split", "a=a1,a2", "--rails", "vsubs")
    assert _kinds(got) == [("fieldsolve_mesh_unsteady", "a1"),
                           ("fieldsolve_mesh_unsteady", "a2")]


@pytest.mark.parametrize("rail, share, known", [
    ("vsubs", 0.7, False), ("vsubs", 0.86, True),  # good solves: up to 14 %
    ("b", 0.86, False), ("b", 0.95, True)])
def test_a_piece_s_c_to_the_rails_must_be_known(tmp_path, rail, share, known):
    lop = {f"{rail}_a1": CUT.get((rail, "a1"), CUT.get(("a1", rail))) * share}
    got = _run("--log", _log(tmp_path / "cut", CUT, **lop), "--totals",
               "--coarser", _log(tmp_path / "c", CUT, mesh="2e-05", **lop),
               "--unsplit", _log(tmp_path / "whole", GOOD),
               "--split", "a=a1,a2", "--rails", rail)
    assert (("fieldsolve_pair_unsteady", "a1") not in _kinds(got)) is known
    assert (got["status"] == "pass") is known


def test_a_net_named_in_full_wins_over_a_label(tmp_path):
    to = {"vsubs": "x,b", "a": "b", "b": "x,c"}
    path = _log(tmp_path / "f", {(to[i], to[j]): v
                                 for (i, j), v in GOOD.items()})
    solve = check_fieldsolve.Solve(str(path))
    assert (solve.net("b"), solve.net("c")) == ("b", "x,c")
    with pytest.raises(checklib.CheckError, match="a label of"):
        solve.net("x")


def test_a_net_of_several_labels_goes_by_one(tmp_path):
    def named(caps):
        return {tuple("b,b_in" if x == "b" else x for x in k): v
                for k, v in caps.items()}
    got = _split(tmp_path, named(CUT), whole=named(GOOD), rails="b_in, vsubs")
    assert got["status"] == "pass"


def test_tiny_c_to_the_rails_is_not_judged(tmp_path):
    whole = {**GOOD, ("vsubs", "a"): -0.01}
    cut = {**CUT, ("vsubs", "a1"): -0.01, ("vsubs", "a2"): -0.01}
    assert _split(tmp_path, cut, whole=whole)["status"] == "pass"


@pytest.mark.parametrize("kw", [
    {"split": "a=a1"}, {"split": "a=a1,a3"}, {"split": "a=a1,a1,a2"},
    {"rails": "vdd"}, {"rails": "a1"}, {"mesh": "3e-05"}, {"panels": 65},
    {"split": "a=a1,a3", "error": GAVE_UP}])
def test_a_split_that_does_not_match_is_an_error(tmp_path, kw):
    got = _split(tmp_path, CUT, **kw)
    assert got["status"] == "error" and got["remediation"]


def test_split_arguments_go_together(tmp_path, coarser):
    got = _run("--log", _log(tmp_path / "f", GOOD), "--coarser", coarser,
               "--unsplit", coarser)
    assert "go together" in got["remediation"]


@pytest.mark.slow
def test_real_solves_of_two_plates_at_two_meshes(tmp_path):
    """FasterCap's own output: self C moves 1.6 % between the two fine meshes
    and 12 % between the two rough ones, and a tolerance the solver cannot
    reach is refused though FasterCap wrote a matrix."""
    for net, z in (("a", 0.0), ("b", 1.0)):
        quads = [f"Q {net} {x} {y} {z} {x + 1} {y} {z} {x + 1} {y + 1} {z} "
                 f"{x} {y + 1} {z}" for x in range(4) for y in range(4)]
        (tmp_path / f"{net}.qui").write_text(
            "\n".join([f"0 {net}", *quads, ""]), encoding="utf-8")
    lst = tmp_path / "t.lst"
    lst.write_text("C a.qui 1 0 0 0\nC b.qui 1 0 0 0\n", encoding="utf-8")
    logs = {}
    for name, mesh, tol in (("rough", 0.3, "1e-3"), ("less", 0.01, "1e-3"),
                            ("fine", 0.003, "1e-3"), ("finer", 0.001, "1e-3"),
                            ("capped", 0.3, "1e-16")):
        logs[name] = tmp_path / f"{name}.log"
        fieldref.solve(lst, logs[name], args=[
            "-b", "-i", "-v", f"-m{mesh}", "-ap", "-f0.3", f"-t{tol}"])
    got = _run("--log", logs["finer"], "--coarser", logs["fine"])
    assert got["status"] == "pass", got
    got = _run("--log", logs["less"], "--coarser", logs["rough"], "--totals")
    assert _kinds(got) == [("fieldsolve_mesh_unsteady", "a"),
                           ("fieldsolve_mesh_unsteady", "b")]
    got = _run("--log", logs["capped"])
    assert _kinds(got) == [("fieldsolve_not_converged", None),
                           ("fieldsolve_mesh_unchecked", None)]
