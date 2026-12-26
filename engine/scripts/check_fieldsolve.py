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
  --coarser  the same input solved with an -m at least MIN_COARSER times
             larger: how far the figures still move is not known without it
  --totals   only each net's total C is used, not single couplings
  --max-move how far a net's self C may move between the two (default 0.02)
  --unsplit  where --log has a net cut into pieces: the solve at the same mesh
             with that net whole. --split names the pieces, --rails the nets
             the pieces' C is compared to. A net with several labels goes by
             any one of them that no other net has.

Findings, all errors:
  fieldsolve_not_converged   the log has an error line (the solver's iteration
                             cap is one) or not one whole matrix
  fieldsolve_unphysical      no layout has this matrix (fieldref.judge). With
                             --totals a pair's two entries may differ, by up to
                             MAX_TOTAL_GAP of the smaller net's self C
  fieldsolve_mesh_unchecked  no --coarser
  fieldsolve_mesh_unsteady   a net's self C moves more than --max-move, or a
                             piece's C to the rails more than the gate allows
                             a pair (fieldref.MAX_MESH_MOVE)
  fieldsolve_pair_unsteady   without --totals: couplings the gate would set
                             aside (fieldref.unsteady). With --split always: a
                             C to the rails whose two directions differ by over
                             fieldref.MAX_MISMATCH (MAX_PAIR_GAP where the
                             substrate is one of the rails)
  fieldsolve_split_sum       the pieces' C, summed, is over MAX_SPLIT_OFF from
                             the whole net's: its total, or its C to the rails

Exit 0: no finding. 1: findings. 2: the logs cannot be compared (not a
FasterCap log, two runs in one log, other nets, another panel count, the second
not coarser), with a remediation.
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
# --coarser: its -m over the other's, and its panels after refinement as a
# share of the other's: the same panels again say nothing of smaller ones.
MIN_COARSER = 1.5
MAX_COARSE_PANELS = 0.9

# the settings FasterCap prints at the head of its log
_NUM = r"(\d[\d.]*(?:[eE][-+]?\d+)?)"
_SETTINGS = {
    "mesh": re.compile(r"Mesh refinement \(-m\): " + _NUM),
    "tolerance": re.compile(r"GMRES tolerance \(-t\): " + _NUM),
    "panels": re.compile(r"^Number of input panels to solver engine: (\d+)",
                         re.M),
}
_REFINED_RE = re.compile(r"^Number of panels after refinement: (\d+)", re.M)
_INPUT_RE = re.compile(r"^Input file: (.*\S)", re.M)


class Solve:
    """One log: its settings, and its matrix or why it has none."""

    def __init__(self, path: str):
        self.path = path
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise checklib.CheckError(f"cannot read {path}: {exc}") from exc
        for name, pattern in _SETTINGS.items():
            found = pattern.findall(text)
            if not found:
                raise checklib.CheckError(
                    f"{path} does not print FasterCap's {name}: give the "
                    "solver's whole output, from its first line")
            if len(found) > 1 and name == "mesh":
                raise checklib.CheckError(
                    f"{path} holds {len(found)} FasterCap runs: solve at one "
                    "mesh (no -a), and give each run a log of its own")
            setattr(self, name, float(found[-1]))
        self.input = next(iter(_INPUT_RE.findall(text)), None)
        self.names, self.m, self.unrun = [], [], None
        try:
            self.names, self.m = fieldref.matrix(text)
        except fieldref.Unrun as exc:
            self.unrun = str(exc)
        refined = _REFINED_RE.findall(text)
        self.refined = int(refined[-1]) if refined else None
        if not self.unrun and self.refined is None:
            raise checklib.CheckError(
                f"{path} does not print the panels after refinement: run "
                "FasterCap with -v and give its whole output")
        if len(set(self.names)) != len(self.names):
            raise checklib.CheckError(
                f"{path} has two conductors of one name: give each net one "
                "conductor name")

    def net(self, label: str) -> str:
        """The conductor `label` names: kpex joins a net's labels by commas."""
        if label in self.names:
            return label
        found = [x for x in self.names if label in x.split(",")]
        if len(found) > 1:
            raise checklib.CheckError(
                f"{self.path}: {label} is a label of {found}: name the net by "
                "all its labels")
        return found[0] if found else label

    def self_c(self, net: str) -> float:
        i = self.names.index(net)
        return self.m[i][i]

    def between(self, some: list[str], others: list[str]) -> float:
        """The sum of the matrix's entries of `some` x `others`, each pair the
        mean of its two."""
        a = [self.names.index(x) for x in some]
        b = [self.names.index(x) for x in others]
        return sum((self.m[i][j] + self.m[j][i]) / 2 for i in a for j in b)

    def apart(self, net: str, others: list[str]) -> float:
        """How far `net`'s row and its column differ over `others`, as a share
        of the larger: 0 where both are under the floor."""
        i, b = self.names.index(net), [self.names.index(x) for x in others]
        row, col = sum(self.m[i][j] for j in b), sum(self.m[j][i] for j in b)
        larger = max(abs(row), abs(col))
        return (abs(row - col) / larger
                if larger > kpexlib.COUPLING_FLOOR_FF else 0.0)

    def facts(self) -> dict:
        return {"log": self.path, "input": self.input, "mesh": self.mesh,
                "tolerance": self.tolerance, "panels": self.refined,
                "nets": len(self.names)}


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


def check_mesh(fine: Solve, coarse: Solve, max_move: float, totals: bool,
               split: dict[str, list[str]], rails: list[str]) -> list[dict]:
    same_input(fine, coarse)
    # the 1e-6: 1.5e-05 is a rounding error under 1.5 x 1e-05
    if (coarse.mesh < MIN_COARSER * fine.mesh * (1 - 1e-6)
            or coarse.tolerance < fine.tolerance):
        raise checklib.CheckError(
            f"{coarse.path} (-m{coarse.mesh:g} -t{coarse.tolerance:g}) is not "
            f"coarser than {fine.path} (-m{fine.mesh:g} "
            f"-t{fine.tolerance:g}): give --coarser a solve with -m at least "
            f"{MIN_COARSER:g} times larger and -t no smaller")
    if coarse.unrun or fine.unrun:
        return []
    if coarse.refined > MAX_COARSE_PANELS * fine.refined:
        raise checklib.CheckError(
            f"{coarse.path} was refined to {coarse.refined} panels and "
            f"{fine.path} to {fine.refined}: too close to say how far the "
            "figures move with the mesh. Give --coarser a larger -m, or solve "
            "--log again at a smaller one")
    if set(coarse.names) != set(fine.names):
        raise checklib.CheckError(
            f"{coarse.path} and {fine.path} have different nets: "
            f"{sorted(set(coarse.names) ^ set(fine.names))}")
    out, compared = [], 0
    pieces = [(p, "C to the rails", fieldref.MAX_MESH_MOVE)
              for ps in split.values() for p in ps]
    for net, what, limit in [*((n, "self C", max_move) for n in fine.names),
                             *pieces]:
        if what == "self C":
            was, now = coarse.self_c(net), fine.self_c(net)
        else:
            was, now = (-x.between([net], rails) for x in (coarse, fine))
        larger = max(abs(was), abs(now))
        if larger <= kpexlib.COUPLING_FLOOR_FF:
            continue
        compared += 1
        move = abs(was - now) / larger
        if move > limit:
            out.append(_finding(
                fine, "fieldsolve_mesh_unsteady",
                f"{net}'s {what} moves {move:.1%} between the two solves "
                f"({was:.4g} fF, {now:.4g} fF), over {limit:.1%}: solve "
                "again on a finer mesh and compare with this one", net,
                move=round(move, 4)))
    if not compared:
        raise checklib.CheckError(
            f"no net of {fine.path} has over {kpexlib.COUPLING_FLOOR_FF} fF, "
            "so nothing was compared: give FasterCap its input in um")
    if not totals:
        at = [coarse.names.index(x) for x in fine.names]
        aside, whole = fieldref.unsteady(
            fine.names, [[coarse.m[i][j] for j in at] for i in at], fine.m)
        if aside or whole:
            pairs = {"-".join(sorted(p)): why for p, why in aside.items()}
            out.append(_finding(
                fine, "fieldsolve_pair_unsteady",
                f"{len(pairs)} couplings are not known well enough to use: "
                + ", ".join(list(pairs)[:5])
                + "".join(f"; the whole matrix: {why}" for why in whole)
                + ". Solve again on a finer mesh, or give --totals if only "
                "the nets' total C is used", pairs=pairs))
    return out


def check_split(cut: Solve, whole: Solve, split: dict[str, list[str]],
                rails: list[str]) -> list[dict]:
    if (cut.mesh, cut.tolerance) != (whole.mesh, whole.tolerance):
        raise checklib.CheckError(
            f"{cut.path} and {whole.path} are not at the same -m and -t: "
            "solve the whole net with the settings of the cut one")
    same_input(cut, whole)
    pieces = [p for ps in split.values() for p in ps]
    unknown = [x for x in pieces + rails if x not in cut.names]
    if unknown and not cut.unrun:
        raise checklib.CheckError(
            f"{cut.path} has no net {unknown}: its nets are {cut.names}")
    if cut.unrun or whole.unrun:
        return []
    to_rails = [whole.net(x) for x in rails]
    joined = {x for x in cut.names if x not in pieces} | set(split)
    missing = ([x for x in [*split, *to_rails] if x not in whole.names]
               + sorted(joined ^ set(whole.names)))
    if missing or len(set(pieces)) != len(pieces) or set(rails) & (
            set(pieces) | set(split)):
        raise checklib.CheckError(
            "--split and --rails do not turn the cut solve's nets into the "
            f"whole one's: {missing or 'a net is named twice'}")
    out = []
    # with --totals too: these couplings are what the pieces are compared on.
    # Good solves have the substrate's two directions further apart
    # (fieldref.unsteady leaves it out), so it gets judge's limit
    limit = (fieldref.MAX_PAIR_GAP if fieldref.SUBSTRATE in rails
             else fieldref.MAX_MISMATCH)
    for solve, nets, to in ((cut, pieces, rails), (whole, split, to_rails)):
        for net in nets:
            if (gap := solve.apart(net, to)) > limit:
                out.append(_finding(
                    solve, "fieldsolve_pair_unsteady",
                    f"{net}'s C to the rails is not known: its row and its "
                    f"column are {gap:.1%} apart (over "
                    f"{limit:.0%}). Solve again on a finer "
                    "mesh", net, apart=round(gap, 4)))
    for net, parts in split.items():
        for what, got, want in (
                ("total C", cut.between(parts, parts), whole.self_c(net)),
                ("C to the rails", -cut.between(parts, rails),
                 -whole.between([net], to_rails))):
            if max(abs(got), abs(want)) <= kpexlib.COUPLING_FLOOR_FF:
                continue
            off = abs(got - want) / max(abs(got), abs(want))
            if off > MAX_SPLIT_OFF:
                out.append(_finding(
                    cut, "fieldsolve_split_sum",
                    f"{net}'s pieces add up to {got:.4g} fF of {what} and the "
                    f"whole net has {want:.4g} fF, {off:.1%} apart (over "
                    f"{MAX_SPLIT_OFF:.0%}): the cut changed the solve, so its "
                    "pieces are not a measurement", net, off=round(off, 4)))
    return out


def _names(text: str) -> list[str]:
    return [x.strip() for x in text.lower().split(",") if x.strip()]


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
    rails = _names(args.rails)
    split = {}
    for item in args.split:
        net, _, parts = item.lower().partition("=")
        net = net.strip()
        split[net] = _names(parts)
        if not net or not split[net]:
            raise checklib.CheckError(f"--split {item}: want NET=PIECE,PIECE")
    if bool(args.unsplit) != bool(split) or bool(split) != bool(rails):
        raise checklib.CheckError("--unsplit, --split and --rails go together")

    solve = Solve(args.log)
    others = {k: Solve(p) for k, p in (("coarser", args.coarser),
                                       ("unsplit", args.unsplit)) if p}
    if "unsplit" in others:
        # by the names the solves have; a name of neither stays, for
        # check_split to refuse
        rails = list(dict.fromkeys(solve.net(x) for x in rails))
        split = {others["unsplit"].net(net): [solve.net(x) for x in parts]
                 for net, parts in split.items()}
    found = []
    for s in (solve, *others.values()):
        if s.unrun:
            found.append(_finding(
                s, "fieldsolve_not_converged", f"{s.unrun}. Its figures are "
                "not a solution: " + (
                    "solve again with a finer -m, which often lets the solver "
                    "converge" if "reported" in s.unrun else
                    "give the whole output of one finished pass (no -a)")))
        elif why := unphysical(s, args.totals):
            found.append(_finding(
                s, "fieldsolve_unphysical",
                "no layout has this matrix: " + "; ".join(why)))
    if "unsplit" in others:
        found += check_split(solve, others["unsplit"], split, rails)
    if "coarser" in others:
        found += check_mesh(solve, others["coarser"], args.max_move,
                            args.totals, split, rails)
    else:
        found.append(_finding(
            solve, "fieldsolve_mesh_unchecked", "one solve does not say how "
            "far its figures still move with the mesh: solve the input at a "
            "coarser -m too and give that log as --coarser"))
    facts = {k: s.facts() for k, s in {"solve": solve, **others}.items()}
    return checklib.report(SCRIPT, args.log, found, **facts), args.out


if __name__ == "__main__":
    sys.exit(checklib.cli_wrap(SCRIPT, lambda: run(sys.argv[1:]), None))
