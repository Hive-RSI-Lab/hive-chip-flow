#!/usr/bin/env python
"""check_fieldsolve.py - may a FasterCap solve made outside the gate be used?

    check_fieldsolve.py --log LOG --coarser LOG [--totals] [--max-move X]
                        [--unsplit LOG --split NET=PIECE,PIECE...
                         --rails NET,NET...] [--out FILE]

pex_sim solves small layouts itself and judges each solve (engine/lib/
fieldref.py). A larger solve is run by hand, and FasterCap exits 0 and writes a
matrix whether or not it is worth reading. This check reads its log.

  --log      the solve whose figures are to be used: FasterCap's whole output,
             one pass at one mesh (no -a)
  --coarser  the same input solved with a coarser -m, or with the same -m and a
             looser -t: how far the figures still move is not known without it
  --totals   only each net's total C is used, not single couplings
  --max-move how far a net's self C may move between the two (default 0.02)
  --unsplit  where --log has a net cut into pieces: the solve at the same mesh
             with that net whole. --split names the pieces, --rails the nets
             the pieces' C is compared to.

Findings, all errors:
  fieldsolve_not_converged   the log has an error line (the solver's iteration
                             cap is one) or not one whole matrix
  fieldsolve_unphysical      no layout has this matrix (fieldref.judge). With
                             --totals a pair's two entries may differ, by up to
                             MAX_TOTAL_GAP of the smaller net's self C
  fieldsolve_mesh_unchecked  no --coarser
  fieldsolve_mesh_unsteady   a net's self C moves more than --max-move
  fieldsolve_split_sum       the pieces' C, summed, is over MAX_SPLIT_OFF from
                             the whole net's: its total, or its C to the rails

Exit 0: no finding. 1: findings. 2: the logs cannot be compared (not a
FasterCap log, other nets, another input, the second not coarser), with a
remediation.
"""
from __future__ import annotations

import argparse
import math
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "lib"))

import checklib  # noqa: E402
import fieldref  # noqa: E402
import kpexlib  # noqa: E402

SCRIPT = "check_fieldsolve"
MAX_MOVE = 0.02
# --totals: a pair's two entries apart, as a share of the smaller net's self C
MAX_TOTAL_GAP = 0.10
MAX_SPLIT_OFF = 0.05

# the settings FasterCap prints at the head of its log
_NUM = r"([-+.\deE]+)"
_SETTINGS = {
    "mesh": re.compile(r"Mesh refinement \(-m\): " + _NUM),
    "tolerance": re.compile(r"GMRES tolerance \(-t\): " + _NUM),
    "panels": re.compile(r"^Number of input panels to solver engine: (\d+)",
                         re.M),
}


class Solve:
    """One log: its settings, and its matrix or why it has none."""

    def __init__(self, path: str):
        self.path = path
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise checklib.CheckError(f"cannot read {path}: {exc}") from exc
        for name, pattern in _SETTINGS.items():
            found = pattern.search(text)
            if not found:
                raise checklib.CheckError(
                    f"{path} does not print FasterCap's {name}: give the "
                    "solver's whole output, from its first line")
            setattr(self, name, float(found.group(1)))
        self.names, self.m, self.unrun = [], [], None
        try:
            self.names, self.m = fieldref.matrix(text)
        except fieldref.Unrun as exc:
            self.unrun = str(exc)
        if len(set(self.names)) != len(self.names):
            raise checklib.CheckError(
                f"{path} has two conductors of one name: give each net one "
                "conductor name")

    def self_c(self, net: str) -> float:
        i = self.names.index(net)
        return self.m[i][i]

    def between(self, some: list[str], others: list[str]) -> float:
        """The sum of the matrix's entries of `some` x `others`, each pair the
        mean of its two."""
        a = [self.names.index(x) for x in some]
        b = [self.names.index(x) for x in others]
        return sum((self.m[i][j] + self.m[j][i]) / 2 for i in a for j in b)

    def facts(self) -> dict:
        return {"log": self.path, "mesh": self.mesh,
                "tolerance": self.tolerance, "nets": len(self.names)}


def _finding(solve: Solve, kind: str, msg: str, net=None, **extras) -> dict:
    return checklib.violation(SCRIPT, "error", solve.path, net, kind,
                              [net] if net else [], msg, SCRIPT, **extras)


def unphysical(solve: Solve, totals: bool) -> list[str]:
    if not totals:
        return fieldref.judge(solve.names, solve.m)
    why = fieldref.judge(solve.names, solve.m, max_pair_gap=math.inf)
    floor = kpexlib.COUPLING_FLOOR_FF
    m, wide = solve.m, []
    for i, a in enumerate(solve.names):
        for j in range(i):
            least = min(m[i][i], m[j][j])
            apart = abs(m[i][j] - m[j][i])
            if least > 0 and apart > floor and apart / least > MAX_TOTAL_GAP:
                wide.append((apart / least, a, solve.names[j]))
    if wide:
        gap, a, b = max(wide)
        why.append(f"{a}-{b} and {b}-{a} differ by {gap:.1%} of the smaller "
                   f"net's self C (over {MAX_TOTAL_GAP:.0%})")
    return why


def same_input(a: Solve, b: Solve) -> None:
    if a.panels != b.panels:
        raise checklib.CheckError(
            f"{a.path} and {b.path} solved different inputs ({a.panels:.0f} "
            f"and {b.panels:.0f} panels): solve one input twice")


def check_mesh(fine: Solve, coarse: Solve, max_move: float) -> list[dict]:
    same_input(fine, coarse)
    looser = (coarse.mesh >= fine.mesh and coarse.tolerance >= fine.tolerance
              and (coarse.mesh, coarse.tolerance)
              != (fine.mesh, fine.tolerance))
    if not looser:
        raise checklib.CheckError(
            f"{coarse.path} (-m{coarse.mesh:g} -t{coarse.tolerance:g}) is not "
            f"coarser than {fine.path} (-m{fine.mesh:g} "
            f"-t{fine.tolerance:g}): give --coarser a solve with a larger -m, "
            "or the same -m and a larger -t")
    if coarse.unrun or fine.unrun:
        return []
    if set(coarse.names) != set(fine.names):
        raise checklib.CheckError(
            f"{coarse.path} and {fine.path} have different nets: "
            f"{sorted(set(coarse.names) ^ set(fine.names))}")
    out = []
    for net in fine.names:
        was, now = coarse.self_c(net), fine.self_c(net)
        larger = max(abs(was), abs(now))
        if larger <= kpexlib.COUPLING_FLOOR_FF:
            continue
        move = abs(was - now) / larger
        if move > max_move:
            out.append(_finding(
                fine, "fieldsolve_mesh_unsteady",
                f"{net}'s self C moves {move:.1%} between the two solves "
                f"({was:.4g} fF, {now:.4g} fF), over {max_move:.1%}: solve "
                "again on a finer mesh and compare with this one", net,
                move=round(move, 4)))
    return out


def check_split(cut: Solve, whole: Solve, split: dict[str, list[str]],
                rails: list[str]) -> list[dict]:
    if (cut.mesh, cut.tolerance) != (whole.mesh, whole.tolerance):
        raise checklib.CheckError(
            f"{cut.path} and {whole.path} are not at the same -m and -t: "
            "solve the whole net with the settings of the cut one")
    same_input(cut, whole)
    if cut.unrun or whole.unrun:
        return []
    pieces = [p for ps in split.values() for p in ps]
    joined = {x for x in cut.names if x not in pieces} | set(split)
    missing = ([x for x in pieces + rails if x not in cut.names]
               + [x for x in [*split, *rails] if x not in whole.names]
               + sorted(joined ^ set(whole.names)))
    if missing or len(set(pieces)) != len(pieces) or set(rails) & (
            set(pieces) | set(split)):
        raise checklib.CheckError(
            "--split and --rails do not turn the cut solve's nets into the "
            f"whole one's: {missing or 'a net is named twice'}")
    out = []
    for net, parts in split.items():
        for what, got, want in (
                ("total C", cut.between(parts, parts), whole.self_c(net)),
                ("C to the rails", -cut.between(parts, rails),
                 -whole.between([net], rails))):
            off = abs(got - want) / (abs(want) or 1.0)
            if off > MAX_SPLIT_OFF:
                out.append(_finding(
                    cut, "fieldsolve_split_sum",
                    f"{net}'s pieces add up to {got:.4g} fF of {what} and the "
                    f"whole net has {want:.4g} fF, {off:.1%} apart (over "
                    f"{MAX_SPLIT_OFF:.0%}): the cut changed the solve, so its "
                    "pieces are not a measurement", net, off=round(off, 4)))
    return out


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--log", required=True)
    ap.add_argument("--coarser")
    ap.add_argument("--totals", action="store_true")
    ap.add_argument("--max-move", type=float, default=MAX_MOVE)
    ap.add_argument("--unsplit")
    ap.add_argument("--split", action="append", default=[])
    ap.add_argument("--rails", default="")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)
    if not 0 < args.max_move < 1:
        raise checklib.CheckError("--max-move is a share between 0 and 1")
    rails = [x.lower() for x in args.rails.split(",") if x]
    split = {}
    for item in args.split:
        net, _, parts = item.lower().partition("=")
        split[net] = [x for x in parts.split(",") if x]
        if not net or not split[net]:
            raise checklib.CheckError(f"--split {item}: want NET=PIECE,PIECE")
    if bool(args.unsplit) != bool(split) or bool(split) != bool(rails):
        raise checklib.CheckError("--unsplit, --split and --rails go together")

    solve = Solve(args.log)
    others = {k: Solve(p) for k, p in (("coarser", args.coarser),
                                       ("unsplit", args.unsplit)) if p}
    found = []
    for s in (solve, *others.values()):
        if s.unrun:
            found.append(_finding(
                s, "fieldsolve_not_converged", f"{s.unrun}. Its figures are "
                "not a solution: solve again with a finer -m, which often "
                "lets the solver converge"))
        elif why := unphysical(s, args.totals):
            found.append(_finding(
                s, "fieldsolve_unphysical",
                "no layout has this matrix: " + "; ".join(why)))
    if "coarser" in others:
        found += check_mesh(solve, others["coarser"], args.max_move)
    else:
        found.append(_finding(
            solve, "fieldsolve_mesh_unchecked", "one solve does not say how "
            "far its figures still move with the mesh: solve the input at a "
            "coarser -m too and give that log as --coarser"))
    if "unsplit" in others:
        found += check_split(solve, others["unsplit"], split, rails)
    return checklib.report(SCRIPT, args.log, found, solve=solve.facts(),
                           **{k: s.facts() for k, s in others.items()}), args.out


if __name__ == "__main__":
    sys.exit(checklib.cli_wrap(SCRIPT, lambda: run(sys.argv[1:])))
