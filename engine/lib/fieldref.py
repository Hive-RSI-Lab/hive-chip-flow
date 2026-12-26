"""fieldref.py - a field solve as pex_sim's third reading of a layout's C
(docs/design.md 1.5, "### M9."; issue #702).

magic and kpex 2.5D work a coupling out from the same per-length tables, so
both can read a net a third low and agree. This module solves the same
layout with FasterCap, which does not use those tables, and compares magic's
C with it one pair of nets at a time.

  - export_input: kpex writes the FasterCap input of the GDS (kpexlib's
    prepared copy, kpex_runner's --fastercap-input-only). kpex's own solve is
    not used: it starts on a coarse mesh and stops when two passes agree,
    which can leave self C figures that are negative.
  - solve: one FasterCap pass on one fixed mesh, run twice: at SOLVE_ARGS'
    mesh and at FINE_ARGS', half its size. The fine solve's figures are the
    ones compared.
  - matrix: the solve's figures, or an Unrun when its log has an error line.
    FasterCap exits 0 and writes a matrix even when it says "Error: not
    converging" at its iteration cap (#766).
  - judge: a matrix is used only if a real layout could have it: no self C
    at or below zero, no positive off-diagonal, no pair (the substrate's
    too) whose two entries are more than MAX_PAIR_GAP apart, no net coupled
    to the others by more than its self C. Both solves must pass.
  - unsteady: what judge accepts is then judged pair by pair, under the
    names the pairs are compared by. One whose two entries in the fine solve
    are more than MAX_MISMATCH apart, or whose figure moves by more than
    MAX_MESH_MOVE between the two meshes, is set aside (listed not compared,
    with the figures): the solve does not know it well enough. A matrix that
    sets aside more than MAX_SET_ASIDE of its pairs is refused whole.
  - compare: magic's pairs against the solve's.

Everything that stops short of an accepted matrix is an Unrun with its
reason. The caller lists that: a solve that did not finish is not a pass.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import checklib
import kpexlib
import layoutlib

# One pass (-ap gives the preconditioner, -f0.01 the solver's own tolerance)
# at a mesh of 1e-4 of the layout's box, and one at 5e-5, whose figures are
# compared.
SOLVE_ARGS = ["-b", "-i", "-v", "-m0.0001", "-ap", "-f0.01"]
FINE_ARGS = ["-b", "-i", "-v", "-m0.00005", "-ap", "-f0.01"]
# -m is relative to the box, the layout with MARGIN_UM of substrate round it,
# so a larger layout is meshed coarser for the same wires. The longest layout
# solved is the longest one these meshes were compared with a finer one on
# (docs/pex.md): dac_tile, 45.6 um, where every pair over the floor that
# `unsteady` keeps is within 6.2 % at 5e-5 of its figure at 3e-5 (vdd-vout,
# 0.07 fF between two large nets, is 21 % apart and set aside), and r2r_dac,
# 37 um, which keeps every pair, each within 3.2 %. sensor_counted (71 um)
# is refused by `judge` at both meshes and stays out.
MAX_LAYOUT_UM = 46.0
MARGIN_UM = 8.0
EXPORT_TIMEOUT = 300.0
SOLVE_TIMEOUT = 600.0
MAX_MISMATCH = 0.10  # a pair's two entries, as a share of the larger
# A pair's two entries this far apart, at either mesh and with the substrate
# too, refuse the whole matrix: one net's row read wrong shows on every pair
# of it, and setting those pairs aside would keep its substrate figure. The
# widest gap in a good solve is 20.8 % (dac_tile's vdd-vout, docs/pex.md).
MAX_PAIR_GAP = 0.25
MAX_MESH_MOVE = 0.10  # a pair's figure at the two meshes, share of the larger
MAX_SET_ASIDE = 1 / 3  # pairs a matrix may set aside before it is refused
MAX_EXCESS = 0.10    # a net's couplings over its self C
SUBSTRATE = "vsubs"  # kpex's name for it, lowercased

_MATRIX_RE = re.compile(r"Dimension (\d+) x \d+\r?\n((?:g\d+_.*\n?)+)")
# FasterCap starts the line of an error it reports with "Error", "ERROR" or
# "Internal error". One of those only says it goes on with the Jacobi
# preconditioner, which changes the speed of a solve and not its answer.
_ERROR_RE = re.compile(r"^[ \t]*(?!internal error: number of two-levels )"
                       r"(?:internal )?error\b.*", re.I | re.M)
_FET_RE = re.compile(r"^[np]fet", re.I)


class Unrun(RuntimeError):
    """The field solve gave no matrix to compare with, and why."""


def layout_um(gds, topcell: str) -> float:
    """The longest side of the box round topcell's conductors (diffusion,
    poly2 and the metals), in um."""
    import klayout.db as kdb

    ly = kdb.Layout()
    ly.read(str(gds))
    cell = ly.cell(topcell)
    box = kdb.DBox()
    for layer in kpexlib.TEXT_LAYERS:
        li = ly.find_layer(layer, 0)
        if li is not None:
            box += cell.dbbox(li)
    return 0.0 if box.empty() else max(box.width(), box.height())


def check_size(box: float) -> None:
    """Refuse the solve box of a layout longer than the mesh was checked on."""
    size = round(box - 2 * MARGIN_UM, 3)
    if size > MAX_LAYOUT_UM:
        raise Unrun(
            f"the layout is {max(size, MAX_LAYOUT_UM + 0.1):.1f} um long, and "
            "the solve's mesh (relative to its box) was only checked on "
            f"layouts up to {MAX_LAYOUT_UM:.1f} um")


def box_um(lst: Path) -> float:
    """The longest side of the solve's own box, in um: every panel of the
    .lst's .geo files, the substrate's MARGIN_UM round the cell included.
    kpex writes them in um, each at offset 0 (a .geo line is T or Q, a name
    and three or four x y z corners)."""
    low, high = [math.inf] * 3, [-math.inf] * 3
    for geo in lst.parent.glob("*.geo"):
        for line in geo.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if not parts or parts[0] not in ("T", "Q"):
                continue
            corners = 3 if parts[0] == "T" else 4
            for k, x in enumerate(map(float, parts[2:2 + 3 * corners])):
                low[k % 3] = min(low[k % 3], x)
                high[k % 3] = max(high[k % 3], x)
    if low[0] > high[0]:
        raise Unrun(f"kpex's FasterCap input {lst.name} has no panels")
    return max(h - lo for h, lo in zip(high, low))


def export_input(work_dir, gds_path, topcell: str,
                 timeout: float = EXPORT_TIMEOUT) -> Path:
    """kpex's FasterCap input (.lst) of gds_path, written under work_dir. A
    layout too large to solve is refused before kpex runs: on a 200 um cell
    the export alone takes 20 s and writes 75 MB."""
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    gds = work_dir / f"{topcell}.field.gds"
    layoutlib.fresh(gds)
    out_dir = work_dir / "out"
    shutil.rmtree(out_dir, ignore_errors=True)
    try:
        kpexlib.prepare_gds(gds_path, gds, topcell)
        check_size(layout_um(gds, topcell) + 2 * MARGIN_UM)
        proc = layoutlib.run_eda(
            ["python", str(kpexlib.RUNNER), str(work_dir / "deck"), "--pdk",
             "gf180mcuD", "--gds", str(gds), "--cell", topcell,
             "--fastercap-input-only", "--out_dir", str(out_dir)],
            cwd=work_dir, timeout=timeout)
    except (kpexlib.KpexError, layoutlib.LayoutError) as exc:
        raise Unrun(f"kpex wrote no FasterCap input: {exc}") from exc
    (work_dir / "export.log").write_text(proc.stdout + proc.stderr,
                                         encoding="utf-8")
    found = sorted(out_dir.glob("*/FasterCap_Input_Files/*.lst"))
    if proc.returncode != 0 or len(found) != 1:
        raise Unrun(f"kpex exited {proc.returncode} with {len(found)} "
                    "FasterCap input files: "
                    f"{(proc.stderr or proc.stdout).strip()[-500:]}")
    return found[0]


def solve(lst: Path, log: Path, timeout: float = SOLVE_TIMEOUT,
          args: list[str] | None = None) -> str:
    """FasterCap's output for `lst` on `args`' mesh (SOLVE_ARGS by default),
    also written to `log`. The solver runs
    in the input's folder (the .lst names its panels relative to it), and
    its swap files (frc*.tmp) go in a folder that is removed with it."""
    layoutlib.fresh(log)
    with tempfile.TemporaryDirectory(prefix="swap-", dir=log.parent) as swap:
        env = dict(os.environ, TMPDIR=swap, TMP=swap, TEMP=swap)
        try:
            proc = checklib.run_tool(
                [str(layoutlib.EDA_BIN), "FasterCap", lst.name,
                 *(SOLVE_ARGS if args is None else args)],
                timeout, cwd=str(lst.parent), env=env, capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as exc:
            raise Unrun("FasterCap did not finish: "
                        f"{checklib.timeout_why(exc)}") from exc
        except OSError as exc:
            raise Unrun(f"FasterCap did not start: {exc}") from exc
    log.write_text(proc.stdout + proc.stderr, encoding="utf-8")
    if proc.returncode != 0:
        raise Unrun(f"FasterCap exited {proc.returncode}: "
                    f"{(proc.stderr or proc.stdout).strip()[-500:]}")
    return proc.stdout


def matrix(text: str) -> tuple[list[str], list[list[float]]]:
    """(net names lowercased, C matrix in fF) of a one-pass FasterCap log.
    A log with an error line is an Unrun whatever matrix follows it. The
    solver runs once per conductor, so one that stops at its iteration cap
    says so once for each conductor it gave up on."""
    errors = [line.strip() for line in _ERROR_RE.findall(text)]
    if errors:
        raise Unrun(f"FasterCap reported {len(errors)} "
                    f"error{'s' * (len(errors) > 1)} in its solve, the "
                    f"first: {errors[0][:300]}")
    found = _MATRIX_RE.findall(text)
    if len(found) != 1:
        raise Unrun(f"FasterCap's log has {len(found)} capacitance matrices, "
                    "not the one its single pass writes")
    size, body = int(found[0][0]), found[0][1]
    rows = [line.split() for line in body.splitlines()]
    try:
        # the input is in um, so FasterCap's figure is in units of 1e-6 F/m
        values = [[1e9 * float(x) for x in r[1:]] for r in rows]
    except ValueError as exc:
        raise Unrun(f"FasterCap's matrix is unreadable: {exc}") from exc
    if len(rows) != size or any(len(v) != size for v in values):
        raise Unrun(f"FasterCap's matrix is not {size} x {size}: it was cut "
                    "short")
    if any(x != x or abs(x) == float("inf") for v in values for x in v):
        raise Unrun("FasterCap's matrix has a figure that is not a number")
    return [re.sub(r"^g\d+_", "", r[0]).lower() for r in rows], values


def _gap(a: float, b: float) -> float:
    """How far apart a pair's two entries are, as a share of the larger."""
    return abs(a - b) / (max(abs(a), abs(b)) or 1.0)


def judge(names: list[str], m: list[list[float]],
          max_pair_gap: float = MAX_PAIR_GAP) -> list[str]:
    """Why this matrix cannot be a layout's; empty when it can. A pair whose
    two entries differ by less than `max_pair_gap` is `unsteady`'s to
    judge."""
    n = range(len(names))
    floor = kpexlib.COUPLING_FLOOR_FF
    why = []
    neg = [names[i] for i in n if m[i][i] <= 0]
    if neg:
        why.append(f"self C at or below zero on {', '.join(neg)}")
    pos = [(names[i], names[j]) for i in n for j in n
           if i != j and m[i][j] > floor]
    if pos:
        why.append(f"{len(pos)} positive off-diagonals, the first "
                   f"{pos[0][0]}-{pos[0][1]}")
    apart = [(_gap(m[i][j], m[j][i]), names[i], names[j]) for i in n
             for j in range(i) if max(abs(m[i][j]), abs(m[j][i])) > floor]
    if apart and max(apart)[0] > max_pair_gap:
        gap, a, b = max(apart)
        why.append(f"{a}-{b} and {b}-{a} are {gap:.0%} apart")
    over = [(-sum(m[i]) / m[i][i], names[i]) for i in n if m[i][i] > 0]
    if over and max(over)[0] > MAX_EXCESS:
        why.append(f"{max(over)[1]}'s couplings add up to {max(over)[0]:.0%} "
                   "more than its self C")
    return why


def unsteady(names: list[str], coarse: list[list[float]],
             fine: list[list[float]], substrate: str = SUBSTRATE
             ) -> tuple[dict[frozenset, str], list[str]]:
    """({pair: why} for each pair over the floor that the solve does not know
    well enough to compare, [why the whole matrix is refused]). `names` and
    `substrate` are as in pair_caps, and so are the pairs: where magic's
    substrate is a drawn net, a net's C to it and to VSUBS is one pair.

    A pair is set aside when its two entries in the fine solve are more than
    MAX_MISMATCH apart, or its figure (the mean of the two) moves by more
    than MAX_MESH_MOVE between the meshes. VSUBS's own entries are left out
    of the first test: its panels are the coarsest and they differ by about
    10 % in a good solve. More than MAX_SET_ASIDE of the pairs set aside,
    those with VSUBS alone left out of the count, refuses the matrix."""
    floor = kpexlib.COUPLING_FLOOR_FF
    nets = [substrate if x == SUBSTRATE else x for x in names]
    # {pair: [first net, second, C both ways at each mesh, the same without
    # VSUBS's part]}
    pairs: dict[frozenset, list] = {}
    for i, a in enumerate(nets):
        for j in range(i):
            if a == nets[j]:
                continue
            row = pairs.setdefault(frozenset((a, nets[j])),
                                   [a, nets[j], [0.0] * 4, [0.0] * 4])
            p, q = (i, j) if row[0] == a else (j, i)
            part = (coarse[p][q], coarse[q][p], fine[p][q], fine[q][p])
            drawn = SUBSTRATE not in (names[i], names[j])
            for k, x in enumerate(part):
                row[2][k] += x
                row[3][k] += x * drawn
    aside, counted, set_aside = {}, 0, []
    for pair, (a, b, both, drawn) in pairs.items():
        if max(map(abs, both)) <= floor:
            continue
        counts = max(map(abs, drawn)) > floor
        counted += counts
        gap = (abs(drawn[2] - drawn[3])
               / (max(abs(both[2]), abs(both[3])) or 1.0))
        cc, fc = -(both[0] + both[1]) / 2, -(both[2] + both[3]) / 2
        move = _gap(cc, fc)
        said = []
        if gap > MAX_MISMATCH:
            said.append(f"its two entries in the field solve are {gap:.0%} "
                        "apart")
        if move > MAX_MESH_MOVE:
            said.append(f"it moves {move:.0%} between the solve's two meshes "
                        f"({cc:.4g} fF, {fc:.4g} fF)")
        if said:
            aside[pair] = ("the field solve does not know this pair well "
                           "enough: " + "; ".join(said))
            if counts:
                set_aside.append(f"{a}-{b} ({'; '.join(said)})")
    why = []
    if counted and len(set_aside) / counted > MAX_SET_ASIDE:
        why.append(f"{len(set_aside)} of its {counted} pairs over the floor "
                   f"are set aside, the first {set_aside[0]}")
    return aside, why


def match_names(names, *known) -> list[str]:
    """`names` with each net kpex names by several labels ("a,a_in") under
    the one of them that the first of the `known` sets with any has. Two or
    none there leave it as it is: which net it is, is not known."""
    out = []
    for name in names:
        labels = set(name.split(","))
        hits = next((h for h in (labels & set(k) for k in known) if h), ())
        out.append(next(iter(hits)) if len(hits) == 1 else name)
    return out


def pair_caps(names, m, substrate: str) -> dict[frozenset, float]:
    """{frozenset of two nets: fF}, each the mean of its two entries, with
    kpex's VSUBS joined to `substrate`, magic's net of it."""
    names = [substrate if x == SUBSTRATE else x for x in names]
    out: dict[frozenset, float] = {}
    for i, a in enumerate(names):
        for j in range(i):
            if a != names[j]:
                key = frozenset((a, names[j]))
                out[key] = out.get(key, 0.0) - (m[i][j] + m[j][i]) / 2
    return out


def device_nets(devices, net_of):
    """What the devices of netlistlib.parse_devices' `devices` mean for the
    comparison: (nets on a fet's gate or a capacitor's plate, {pair of nets a
    capacitor or resistor joins: its model}, pairs a fet joins gate to
    source or drain)."""
    gated, joined, fet_pairs = set(), {}, set()
    for dev in devices:
        nets = [net_of(x) for x in dev["nodes"]]
        if _FET_RE.match(dev["model"]):
            d, g, s = nets[:3]
            gated.add(g)
            fet_pairs |= {frozenset((g, x)) for x in (d, s) if x != g}
            continue
        if dev["model"].lower().startswith("cap_"):
            gated.update(nets)
        for a in nets:
            for b in nets:
                if a != b:
                    joined[frozenset((a, b))] = dev["model"]
    return gated, joined, fet_pairs


def compare(magic: dict, field: dict, nets, substrate: str, gated: set,
            skip: dict[str, str], skip_pairs: dict[frozenset, str],
            tolerance: float = kpexlib.TOLERANCE,
            floor_ff: float = kpexlib.COUPLING_FLOOR_FF) -> dict:
    """magic's net_parasitics ({net: {c_to}}) against pair_caps' `field` for
    each pair of `nets`. `skip` {net: reason} and `skip_pairs` {pair: reason}
    are not compared, nor is the substrate term of a net in `gated`: the
    solve counts the gate's C to the channel, which the device model has.
    Returns {terms, not_compared, disagree}; a pair under the floor in both
    is in none of them."""
    solved = {n for pair in field for n in pair}
    nets = set(nets) | {substrate}
    terms, left_out, bad = [], [], []
    use = []
    for net in sorted(nets):
        why = skip.get(net)
        if why is None and net not in solved:
            why = ("the field solve has no net of this name: it names a net "
                   "by its label in the layout")
        if why is None and net not in magic:
            why = "magic's netlist has no net of this name"
        if why is None:
            use.append(net)
        else:
            left_out.append({"net": net, "reason": why})
    for i, a in enumerate(use):
        for b in use[i + 1:]:
            pair = frozenset((a, b))
            mc = magic[a]["c_to"].get(b, 0.0)
            fc = field.get(pair, 0.0)
            if max(mc, fc) < floor_ff:
                continue
            row = {"nets": [a, b], "magic_ff": round(mc, 5),
                   "field_ff": round(fc, 5)}
            why = skip_pairs.get(pair)
            if why is None and substrate in pair and pair & gated - {substrate}:
                why = ("a gate or capacitor net to the substrate: the solve "
                       "counts C the device model has")
            if why is not None:
                left_out.append({**row, "reason": why})
                continue
            off = kpexlib._off(mc, fc)
            row["off"] = None if off is None else round(off, 4)
            terms.append(row)
            if off is None or off > tolerance:
                bad.append(row)
    return {"tolerance": tolerance, "floor_ff": floor_ff, "terms": terms,
            "not_compared": left_out, "disagree": bad}


def solve_layout(work_dir, gds_path, topcell: str):
    """(names, coarse matrix, fine matrix, the fine solve's log path) of the
    layout's two solves, each accepted by `judge`, or Unrun. Its pairs are
    still to be judged one by one (`unsteady`)."""
    work_dir = Path(work_dir)
    lst = export_input(work_dir, gds_path, topcell)
    check_size(box_um(lst))
    log = work_dir / "fastercap.log"
    solves = []
    for args, path in ((SOLVE_ARGS, work_dir / "fastercap.coarse.log"),
                       (FINE_ARGS, log)):
        names, m = matrix(solve(lst, path, args=args))
        why = judge(names, m)
        if why:
            mesh = next(a for a in args if a.startswith("-m"))[2:]
            raise Unrun(f"FasterCap's matrix at {mesh} is not one a "
                        "layout can have: " + "; ".join(why))
        solves.append((names, m))
    (names, coarse), (fine_names, fine) = solves
    if fine_names != names:
        raise Unrun("FasterCap named the nets differently at the two meshes: "
                    f"{names} and {fine_names}")
    return names, coarse, fine, log
