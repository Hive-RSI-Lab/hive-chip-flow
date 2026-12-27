#!/usr/bin/env python
"""optimise.py - the optimise loop (docs/design.md section 4, "### M7." and
"### M8."). Two halves share `start`, meta.json and trials.tsv, and `start`
picks the half from the target's suffix:

- RTL (M7, /vde's `optimise` verb): `start` freezes the evaluator and
  scores trial 0; then per trial the optimiser agent edits the one target
  file and `trial` scores it; `finish` runs the full gates on the winner.
- sizing (M8, /ade's `optimise` verb): `start` freezes the evaluator and
  `numeric` runs scipy differential evolution against it.

    optimise.py start --workspace DIR --target rtl/<file>.v
                [--objective area|slack|power|score] [--trials N]
                [--wall MIN] [--patience K] [--out FILE]
    optimise.py trial --workspace DIR --note "one line" [--out FILE]
    optimise.py finish --workspace DIR [--out FILE]
    optimise.py start --workspace DIR --target sizing/sizing.yaml
                [--objective margin] [--out FILE]
    optimise.py numeric --workspace DIR [--timeout SEC]
                [--bounding N] [--check-every K] [--rounds N] [--workers 1|2]
                [--popsize N] [--maxiter N] [--seed N] [--out FILE]

RTL LOOP. The workspace must be a git repo with a clean tree, and the target
one tracked file under rtl/. `start` copies spec.yaml, the synth script, the
liberty path and its sha, an SDC built from the spec's clock, tb/, formal/,
the holdout's hash, the port list, `must_keep` and rtl/lint_allow.yaml into
optimise/evaluator/, hashes it into meta.json and state.optimise, and scores
the starting RTL as trial 0 (refused if it fails a constraint). `trial`:
reverts every changed path but the target (ENGINE_OUTPUTS are left alone),
re-hashes the evaluator and aborts the loop on a mismatch, then in a scratch
workspace built from the frozen copies runs the constraints - lint, sim,
formal at depth <= FAST_FORMAL_DEPTH, then seq_equiv (#85: seqequivlib
proves the trial's RTL sequentially equivalent to the baseline RTL `start`
froze into optimise/evaluator/baseline_rtl/, at the spec's ports from
reset; a counterexample rejects the trial and its port, clock and VCD go in
the detail; a proof that times out or cannot model the design is
`unproven`, and the trial stands on the tests alone) - and, if they pass,
the metric: yosys
with the frozen script for cell area, the netlist's ports against the
locked list, every `must_keep` cell still present, OpenSTA with the frozen
SDC for worst slack and for power from the VCD the testbench wrote. Slack
>= 0 is a constraint unless slack is the objective. A trial is kept (a git
commit of the target) only if every constraint passes AND the score beats
the best so far; otherwise `git checkout -- <target>`. The score is higher-
is-better: -area, slack, -power, or for `score` the mean of area and power
relative to trial 0. One row per trial in RTL_TSV_FIELDS order. The loop
reports `stop` at N trials, the wall budget, or K non-improving trials in a
row, and refuses further trials. `finish` checks the holdout is unchanged,
then runs holdout, formal at the spec's own depth and mutate on the winner;
a winner that fails is discarded and the next earlier kept trial (then the
baseline) is tried and restored - exit 1 if none passes.

A SPEC HARDEN BUILDS (#63: it has tt_pins, check_synth.recipe "librelane")
is scored on the netlist harden builds from: the metric also runs the synth
gate's own LibreLane run (Yosys.Synthesis with the block's resolved config,
then pre-PnR OpenSTA) on the scratch workspace, and the trial's area, cell
count and slack are that run's - slack at the synthesis liberty's corner,
the one the synth gate fails on, every corner's recorded beside it. `start`
freezes harden/config.override.json and harden/constraints.sdc (when
present) into the evaluator, so they are hashed with the rest; when the
spec-only SDC cannot be built (a constraints.sdc or several domains) the
trial has no power figure.
The generic yosys run still checks the block's own ports and, with a
spec-only SDC, gives power from the testbench's waves (the RTL VCD's names
do not map onto LibreLane's flattened wrapper netlist).

SIZING SEARCH. Built directly against sim_run.py; none of the RTL half's
synth/OpenSTA/VCD machinery applies to a sizing search.

EVALUATOR (section 4: "freezes the evaluator... hashes it"): `start` copies
tb/ (every bench + its .bounds.json sidecar) and the target file's OWN
starting content into `optimise/evaluator/`, hashes that directory
(statelib's dir_text norm - the same one invalidation.yaml uses for tb/) and
records {target, objective, evaluator_sha} in `optimise/meta.json` and in
state.optimise (trials 0, best null) when the workspace has a state.json;
`numeric` updates state.optimise with its trial count and best trial, so a
session resuming from state.json alone sees the search ran.
`numeric` re-hashes tb/ + the target's CURRENT content against that record
and refuses (CheckError, exit 2 - never silently proceeds) on a mismatch,
same as section 4's own per-trial check ("re-hashes the evaluator and
aborts on a mismatch") - here checked once at the start of the run rather
than every single scipy function evaluation, since a differential-evolution
objective is called hundreds of times and only the WORKSPACE'S OWN tb/ or
target changing underneath the search (a human editing the spec mid-run)
is the thing this guards against, not the search's own candidate values
(which never touch disk until the very end - see below).

OBJECTIVE (section 4: "the score the spec declares (power at the spec-
meeting point, or the smallest margin across measures)"): `margin` (the
default, and the only one implemented - a power objective needs a power
measure this milestone's corpus rungs do not have) is
min-over-every-declared-bound of that measure's own normalized distance
inside its bound (0 at the edge, negative outside it, unbounded above
inside it) - maximized by minimizing its negation, since scipy's
`differential_evolution` only minimizes. A bench that errors, fails to
converge, or never printed a declared measure scores a large negative
margin (MISSING_MEASURE_PENALTY) - never silently 0 or skipped, matching
this milestone's own rule that such a run is a failure, not a pass.

ONE FILE, WRITTEN ONCE (the write-set rule, section 4: "The write set is
one file, enforced by the diff" - the digital loop's own mechanism, a git
diff per trial, does not fit a search that calls its objective hundreds of
times per run): a trial's candidate sizing values live ONLY in memory
(passed straight into sim_run.run_workspace_benches's `sizing` argument,
never written to sizing.yaml) until the search concludes; then the file is
written at most once, with the sizing chosen by the gate below. Every
evaluation gets its own trials.tsv row (trial, timestamp, the sizing's
sha, score, kept, note), appended and flushed the moment it finishes, so a
crash partway through costs no trial that already ran. On a search row
`kept` means it beat the round's best so far; on a full-corner row it
means the sizing passed sim_pvt's own run.

CORNER-AWARE SEARCH (section 4: "Every K-th kept trial and the winner run
the full corner set"; issue #103). The full corner set is
check_sim_pvt.sweep - the very run the sim_pvt gate makes, same corners,
same pad conditions, same pass rule (no violation at any severity).
0. The benches, the netlist and the spec are read as that run reads them,
   with no simulation. A finding there (a transient step coarser than the
   bench's edges, a passive corner no bench selects, a bound no corner
   scores) is there for every sizing, a warning included, so none could
   pass and the search ends at once: `refused: sizing_cannot_clear`,
   exit 1, trials 0 (#561).
1. Trial 0 runs the starting sizing through it. The search corners are the
   typical corner plus the --bounding (default 3) corners with the least
   margin in that run, worst first.
2. A trial's score is the minimum margin over the search corners' results.
   Every --check-every (default 5) kept trial of a round also runs the
   full set.
3. A round is one differential-evolution run (round N seeds --seed+N-1,
   later rounds start from the last winner). Its winner runs the full set;
   if it fails, the corners every failing full-set run was worst at join
   the search corners and the next round starts, up to --rounds (default
   3).
4. THE GATE ON WRITE-BACK: of every sizing that passed the full set (the
   start, K-th kept trials, round winners), the one with the most margin
   is written - a sizing that failed it never is. The file on disk is then
   run once more ("on disk, full corner set"); should that fail, the
   starting text is restored and re-run. `status` is that last run's
   verdict, so pass means sim_pvt passes the file as it now stands, with
   no fix-up step; violations means no sizing found passes every corner
   and the file is as it was.
DRAWABLE SIZES. scipy searches each parameter continuously, but a layout
generator draws only some sizes: on the manufacturing grid, a mirror whose
width is a whole number of its unit device. sizing.yaml may say so per
parameter: `grid: G` (the value is a whole multiple of G), or `ratio_of:
BASE` with `ratio_step: S` (the value is BASE's value times a whole
multiple of S, at least S). Each candidate is snapped to the nearest such
value inside its [min, max] BEFORE it is scored (`snap`), so every trial,
every full-corner check and so the winner are drawable sizings, and the
file written is exactly the sizing the corner gate passed - nothing is
rounded afterwards. A candidate with no drawable value in range (a tied
parameter's range holds no multiple of its base) scores
MISSING_MEASURE_PENALTY with no simulation. The starting sizing is scored
as written.
--workers 2 scores two candidates at once (scipy's deferred updating),
each in its own log/optimise/w<N>/ directory; more is refused (the memory
cap).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sys
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ENGINE = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))
import checklib  # noqa: E402
from check_synth import must_keep_missing  # noqa: E402
import sim_run  # noqa: E402
import padlib  # noqa: E402
import simlib  # noqa: E402
import speclib  # noqa: E402
import statelib  # noqa: E402
from checklib import CheckError  # noqa: E402

SCRIPT = "optimise"
DEFAULT_TIMEOUT = 30.0
MISSING_MEASURE_PENALTY = -1e6
EVALUATOR_SUBDIR = "optimise/evaluator"
META_PATH = "optimise/meta.json"
TSV_PATH = "optimise/trials.tsv"
TSV_FIELDS = ["trial", "timestamp", "target_sha", "score", "kept", "note"]
DEFAULT_BOUNDING = 3
DEFAULT_CHECK_EVERY = 5
DEFAULT_ROUNDS = 3
MAX_WORKERS = 2


def target_sha(sizing: dict) -> str:
    canon = json.dumps(sizing, sort_keys=True)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]


def hash_evaluator(ws: Path, target_rel: str) -> str:
    """dir_text-normalized hash of tb/ plus the target file's own content -
    "the bench, its bounds, ... the port list" (section 4) narrowed to what
    an analog sizing search actually reads: tb/'s bench+bounds files and the
    sizing target itself."""
    h = hashlib.sha256()
    tb_dir = ws / "tb"
    for p in sorted(tb_dir.rglob("*")):
        if p.is_file():
            h.update(p.relative_to(ws).as_posix().encode("utf-8"))
            h.update(statelib.hash_artifact(p, "text_eol").encode("utf-8"))
    target = ws / target_rel
    if target.is_file():
        h.update(target_rel.encode("utf-8"))
        h.update(statelib.hash_artifact(target, "json_canonical").encode("utf-8"))
    return h.hexdigest()


def load_sizing_yaml(path: Path) -> dict:
    import yamlio
    if not path.is_file():
        raise CheckError(f"no sizing file at {path}")
    data = yamlio.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not data:
        raise CheckError(f"{path} must be a non-empty mapping of "
                         "{name: {value, min, max}}")
    for name, spec in data.items():
        if not isinstance(spec, dict) or not all(
                k in spec for k in ("value", "min", "max")):
            raise CheckError(f"{path}: {name!r} needs value/min/max")
    drawable_rules(data, path)
    return data


def drawable_rules(sizing: dict, path) -> None:
    """Refuse a malformed drawable rule (`grid`, `ratio_of`, `ratio_step`;
    see snap) before a search spends a trial on it, and a parameter the
    search can move (min below max) that has neither rule: snap leaves it
    as it is, so the search would propose sizes off the manufacturing grid
    that only DRC or LVS on the drawn layout catches (sizing_grid_missing).
    The rule is per parameter, not per w=/l= use, since netlists also pass
    sizes through other names (r_length=)."""
    for name, spec in sizing.items():
        grid, of = spec.get("grid"), spec.get("ratio_of")
        if grid is not None and (isinstance(grid, bool) or not isinstance(
                grid, (int, float)) or grid <= 0):
            raise CheckError(f"{path}: {name!r} grid {grid!r} must be a "
                             "positive number (the step its value is a "
                             "whole multiple of)")
        if "ratio_step" in spec and of is None:
            raise CheckError(f"{path}: {name!r} has ratio_step but no ratio_of")
        if of is None:
            continue
        if grid is not None:
            raise CheckError(f"{path}: {name!r} declares both grid and "
                             f"ratio_of - a whole multiple of {of!r} is on "
                             f"{of!r}'s grid already, so give it ratio_of only")
        if of not in sizing or of == name:
            raise CheckError(f"{path}: {name!r} ratio_of {of!r} is not "
                             "another parameter in this file")
        if "ratio_of" in sizing[of]:
            raise CheckError(f"{path}: {name!r} ratio_of {of!r}, which is "
                             "itself a ratio_of another - tie both to the "
                             "same base parameter")
        step = spec.get("ratio_step", 1)
        if isinstance(step, bool) or not isinstance(step, int) or step < 1:
            raise CheckError(f"{path}: {name!r} ratio_step {step!r} must "
                             "be a whole number from 1")
    missing = [name for name, spec in sizing.items()
               if spec.get("grid") is None and spec.get("ratio_of") is None
               and float(spec["min"]) < float(spec["max"])]
    if missing:
        raise CheckError(
            f"sizing_grid_missing: {path}: {', '.join(map(repr, missing))} "
            "can move (min below max) but declare neither grid nor ratio_of, "
            "so a search would propose sizes the layout cannot draw - give "
            "each `grid:` (5.0e-9 for a width or length in m, 1 for a count "
            "such as m or nf) or `ratio_of:`, or set min equal to max")


def _whole(lo: float, hi: float, unit: float, want: float,
           least: int | None = None) -> int | None:
    """The whole number k nearest `want` with k*unit inside [lo, hi] (and
    k >= least); None when no such k exists."""
    kmin = math.ceil(lo / unit - 1e-9)
    kmax = math.floor(hi / unit + 1e-9)
    if least is not None:
        kmin = max(kmin, least)
    if kmin > kmax:
        return None
    return min(max(round(want), kmin), kmax)


def snap(sizing: dict) -> dict | None:
    """`sizing` with each value moved to the nearest one the layout can
    draw inside its [min, max]: a multiple of its `grid`, or, with
    `ratio_of: base` (and `ratio_step: s`, default 1), base's snapped value
    times a whole multiple of s (at least s). A parameter with neither is
    left as it is. None when some tied parameter has no such multiple
    inside its range at this base value. Pure."""
    out = {n: dict(spec) for n, spec in sizing.items()}
    for name, spec in out.items():
        grid = spec.get("grid")
        if grid is None or "ratio_of" in spec:
            continue
        k = _whole(spec["min"], spec["max"], grid, spec["value"] / grid)
        if k is None:
            return None
        spec["value"] = float(f"{k * grid:.12g}")
    for name, spec in out.items():
        if "ratio_of" not in spec:
            continue
        unit = out[spec["ratio_of"]]["value"] * spec.get("ratio_step", 1)
        if unit <= 0:
            return None
        k = _whole(spec["min"], spec["max"], unit, spec["value"] / unit, 1)
        if k is None:
            return None
        spec["value"] = float(f"{k * unit:.12g}")
    return out


def write_sizing_yaml(path: Path, sizing: dict) -> None:
    import yaml
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(sizing, sort_keys=True), encoding="utf-8")


def measure_margin(value: float, bound: dict) -> float:
    """Normalized distance inside [min, max] - 0 at an edge, negative
    outside, unbounded (but typically <= ~1) well inside. Normalized by the
    bound's own width (or magnitude, for a one-sided bound) so measures in
    different units can still be combined by a plain min()."""
    lo, hi = bound.get("min"), bound.get("max")
    if lo is not None and hi is not None:
        width = hi - lo
        m = min(value - lo, hi - value)
        return m / width if width else m
    if lo is not None:
        return (value - lo) / abs(lo) if lo else (value - lo)
    if hi is not None:
        return (hi - value) / abs(hi) if hi else (hi - value)
    return 0.0


def full_corner_margin(results: list[dict],
                       benches: list[tuple[Path, str, list[dict]]]) -> float:
    """The worst (minimum) normalized measure margin over
    sim_run.run_workspace_benches()'s per-corner `results`: a search
    trial's score over its corners, and a full-corner check's logged
    trials.tsv score. A bench that errors or never printed a declared
    measure scores MISSING_MEASURE_PENALTY. The pass/fail call itself is
    the run's own `violations`, not this number."""
    bounds_by_bench = {bench_path.name: bounds for bench_path, _text, bounds
                       in benches}
    worst = None
    for r in results:
        if r["engine_errors"]:
            worst = MISSING_MEASURE_PENALTY if worst is None \
                   else min(worst, MISSING_MEASURE_PENALTY)
            continue
        for b in bounds_by_bench.get(r["bench"], []):
            if not simlib.scored_at(b, r["names"]) \
                    or not padlib.scored_in(b, r.get("condition")):
                continue
            key = b["measure"].lower()
            m = (measure_margin(r["measures"][key], b) if key in r["measures"]
                else MISSING_MEASURE_PENALTY)
            worst = m if worst is None else min(worst, m)
    return worst if worst is not None else MISSING_MEASURE_PENALTY


def run_start(argv=None):
    ap = argparse.ArgumentParser(description="freeze the evaluator")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--target", required=True,
                    help="repo-relative sizing file, e.g. sizing/sizing.yaml")
    ap.add_argument("--objective", default="margin", choices=["margin"])
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)

    ws = Path(args.workspace)
    sizing = load_sizing_yaml(ws / args.target)
    ev_sha = hash_evaluator(ws, args.target)
    meta = {"target": args.target, "objective": args.objective,
           "evaluator_sha": ev_sha, "started_at": time.time()}
    meta_path = ws / META_PATH
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps(meta, indent=1), encoding="utf-8")

    tsv_path = ws / TSV_PATH
    tsv_path.parent.mkdir(parents=True, exist_ok=True)
    with open(tsv_path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f, delimiter="\t").writerow(TSV_FIELDS)
    _record_state(ws, {"trials_run": 0, "evaluator_sha": ev_sha})

    payload = {"script": SCRIPT, "status": "pass", "meta": meta,
              "sizing_params": list(sizing)}
    return payload, args.out


def corner_margins(results: list[dict],
                   benches: list[tuple[Path, str, list[dict]]]) -> dict:
    """{corner name: full_corner_margin over that corner's results alone},
    in the order the corners first appear in `results`."""
    by_corner: dict[str, list[dict]] = {}
    for r in results:
        by_corner.setdefault(r["corner"], []).append(r)
    return {name: full_corner_margin(rs, benches)
            for name, rs in by_corner.items()}


def bounding_corners(results: list[dict],
                     benches: list[tuple[Path, str, list[dict]]],
                     typical: str, n: int) -> list[str]:
    """The `n` corners of a full-corner run (not `typical`) with the least
    margin, worst first: the corners that bound the design."""
    margins = corner_margins(results, benches)
    ranked = sorted((m, name) for name, m in margins.items()
                    if name != typical)
    return [name for _m, name in ranked[:n]]


def run_numeric(argv=None):
    from concurrent.futures import ThreadPoolExecutor
    import queue
    import threading

    from scipy.optimize import differential_evolution

    import check_pex_sim
    import check_sim_pvt

    ap = argparse.ArgumentParser(description="scipy differential evolution "
                                 "over sizing/sizing.yaml")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                    help="per-trial ngspice timeout")
    ap.add_argument("--popsize", type=int, default=6)
    ap.add_argument("--maxiter", type=int, default=15)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--bounding", type=int, default=DEFAULT_BOUNDING,
                    help="corners scored with tt on every trial: the ones "
                    "with the least margin in the last full-corner run")
    ap.add_argument("--check-every", type=int, default=DEFAULT_CHECK_EVERY,
                    help="every K-th kept trial runs the full corner set")
    ap.add_argument("--typical-maxiter", type=int, default=None,
                    help="generations of the typical-only stage a start "
                    "that fails at typical searches first (default: "
                    "--maxiter; 0 skips the stage)")
    ap.add_argument("--rounds", type=int, default=DEFAULT_ROUNDS,
                    help="searches at most; a winner that fails the full "
                    "corner set adds its worst corners and searches again")
    ap.add_argument("--workers", type=int, default=1,
                    help=f"evaluations at once, 1 to {MAX_WORKERS}")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)
    if not 1 <= args.workers <= MAX_WORKERS:
        raise CheckError(f"--workers must be 1 to {MAX_WORKERS} (each "
                         "evaluation is a set of ngspice runs; the cap keeps "
                         "a search inside its memory share)")
    if args.typical_maxiter is None:
        args.typical_maxiter = args.maxiter
    for flag, v in (("--bounding", args.bounding), ("--rounds", args.rounds),
                    ("--check-every", args.check_every),
                    ("--typical-maxiter", args.typical_maxiter)):
        if v < (0 if flag in ("--bounding", "--typical-maxiter") else 1):
            raise CheckError(f"{flag} {v} is out of range")

    ws = Path(args.workspace)
    meta_path = ws / META_PATH
    if not meta_path.is_file():
        raise CheckError(f"no {meta_path} - run `optimise.py start` first")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("kind") == "rtl":
        raise CheckError("`numeric` searches a sizing file; this "
                         "workspace's optimise run is an RTL loop (`trial`)")
    target_rel = meta["target"]

    current_sha = hash_evaluator(ws, target_rel)
    if current_sha != meta["evaluator_sha"]:
        raise CheckError(
            "the evaluator changed since `optimise.py start` "
            f"(was {meta['evaluator_sha']}, now {current_sha}) - tb/ or "
            f"{target_rel} was edited mid-run; re-run `start`")

    target_path = ws / target_rel
    start_text = target_path.read_text(encoding="utf-8")
    start_sizing = load_sizing_yaml(target_path)
    names = sorted(start_sizing)
    bounds_arr = [(start_sizing[n]["min"], start_sizing[n]["max"]) for n in names]

    eda_bin = sim_run.EDA_BIN
    t_root = sim_run.toolchain_root(eda_bin)  # once: a trial each is a process each
    sweep, _scoped_out = sim_run.spec_sweep(ws)
    by_name = {c["name"]: c for c in sweep}
    typical = check_pex_sim.typical_corner(sweep)["name"]

    benches = []
    for bench_path, bounds_path in sim_run.find_benches(ws):
        benches.append((bench_path, bench_path.read_text(encoding="utf-8"),
                       simlib.load_bounds(bounds_path)))

    # what sim_pvt reports before it simulates anything, it reports for
    # every sizing
    faults = check_sim_pvt.sweep(ws, sizing=start_sizing, eda_bin=eda_bin,
                                 simulate=False)[0]["violations"]
    if faults:
        return (bench_fault_refusal(faults, start_sizing, target_rel),
                args.out)

    out_root = ws / "log" / "optimise"
    import shutil
    shutil.rmtree(out_root, ignore_errors=True)
    slots: queue.Queue = queue.Queue()
    for i in range(args.workers):
        slots.put(i)

    tsv_path = ws / TSV_PATH
    tsv_path.parent.mkdir(parents=True, exist_ok=True)
    # Appended and flushed ONE ROW AT A TIME (never buffered in memory and
    # written once at the end): a search calls its objective hundreds of
    # times over real ngspice runs and can run for minutes, and a crash or a
    # kill partway through must not cost every trial that already ran.
    tsv_file = open(tsv_path, "a", newline="", encoding="utf-8")
    tsv_writer = csv.DictWriter(tsv_file, fieldnames=TSV_FIELDS, delimiter="\t")
    lock = threading.Lock()
    trial_counter = {"n": 0}
    search = {"corners": [typical], "best": None, "kept": 0}
    passed: list[dict] = []    # sizings that passed the full corner set
    failed_at: list[str] = []  # worst corners of full-corner failures

    def sizing_from_x(x) -> dict | None:
        # snapped HERE, before scoring: every sizing the search scores, and
        # so every winner, is one the layout can draw (sizing.yaml's grid
        # and ratio_of rules) - never rounded after the corner gate passed
        return snap({n: {**start_sizing[n], "value": float(v)}
                     for n, v in zip(names, x)})

    def write_row(sizing: dict, score: float, kept: bool, note: str) -> int:
        with lock:
            n = trial_counter["n"]
            tsv_writer.writerow({"trial": n, "timestamp": round(time.time(), 3),
                                 "target_sha": target_sha(sizing),
                                 "score": round(score, 6), "kept": kept,
                                 "note": note})
            tsv_file.flush()
            trial_counter["n"] += 1
            return n

    def full_check(sizing: dict | None, note: str, slot: int) -> dict:
        """sim_pvt's own run (check_sim_pvt.sweep) on `sizing`, never
        written to disk (None: the file on disk). One trials.tsv row; the
        kept column holds its pass/fail."""
        result, _ = check_sim_pvt.sweep(
            ws, sizing=sizing, eda_bin=eda_bin,
            out_subdir=f"log/optimise/w{slot}/pvt")
        ok = not result["violations"]
        margin = full_corner_margin(result["results"], benches)
        recorded = sizing if sizing is not None else load_sizing_yaml(target_path)
        trial = write_row(recorded, margin, ok, note)
        check = {"trial": trial, "sizing": recorded,
                 "pass": ok, "margin": margin, "result": result}
        with lock:
            if ok and sizing is not None:
                passed.append(check)
            else:
                failed_at.extend(bounding_corners(
                    result["results"], benches, typical, args.bounding))
        return check

    def score(sizing: dict, slot: int) -> float:
        """One trial: every bench at the search's corners (tt plus the
        bounding ones), through the same bench runner sim_pvt uses."""
        result = sim_run.run_workspace_benches(
            ws, eda_bin=eda_bin, corners=[by_name[c] for c in search["corners"]],
            timeout=args.timeout, check=SCRIPT,
            out_subdir=f"log/optimise/w{slot}/trial", sizing=sizing,
            scope_corners=sweep, t_root=t_root)
        return full_corner_margin(result["results"], benches)

    def evaluate(sizing: dict, note: str, checked: bool = False) -> float:
        slot = slots.get()
        try:
            s = score(sizing, slot)
            with lock:
                best = search["best"]
                kept = best is None or s > best[0]
                if kept:
                    search["best"] = (s, sizing)
                    search["kept"] += 1
                check_now = (kept and not checked
                             and search["kept"] % args.check_every == 0)
            write_row(sizing, s, kept, note)
            if check_now:
                full_check(sizing, "kept trial, full corner set", slot)
            return s
        finally:
            slots.put(slot)

    def objective(x) -> float:
        sizing = sizing_from_x(x)
        if sizing is None:
            # no drawable sizing near this point: scored as a failed bench
            # would be, with no simulation spent on it
            write_row({n: float(v) for n, v in zip(names, x)},
                      MISSING_MEASURE_PENALTY, False,
                      "differential_evolution, not drawable")
            return -MISSING_MEASURE_PENALTY
        return -evaluate(sizing, "differential_evolution")

    pool = ThreadPoolExecutor(args.workers) if args.workers > 1 else None
    rounds = []
    typical_stage = None
    message = None
    try:
        # trial 0: the starting sizing through sim_pvt's own run - whether
        # it already passes, and the corners that bound it
        start_check = full_check(start_sizing, "starting sizing, full corner set", 0)
        search["corners"] = [typical] + bounding_corners(
            start_check["result"]["results"], benches, typical, args.bounding)
        failed_at.clear()
        start_score = evaluate(start_sizing, "starting sizing", checked=True)
        x0, init, done = None, "latinhypercube", False
        start_typical = corner_margins(
            start_check["result"]["results"], benches).get(
                typical, MISSING_MEASURE_PENALTY)
        if start_typical < 0 and args.typical_maxiter:
            # a start that fails even at typical (a random one, say) is
            # far from any design: most of the space misses typical, and
            # every trial there would pay for the bounding corners too.
            # Search typical alone first - a third of a trial's runs -
            # and start the corner rounds from where that search ended
            corner_set, search["corners"] = search["corners"], [typical]
            search["best"], search["kept"] = None, 0
            stage = differential_evolution(
                objective, bounds_arr, seed=args.seed,
                popsize=args.popsize, maxiter=args.typical_maxiter,
                polish=False, tol=1e-3, workers=pool.map if pool else 1,
                updating="deferred" if pool else "immediate")
            message = stage.message
            winner = search["best"][1]
            already = [c for c in passed if c["sizing"] is winner]
            check = already[0] if already else full_check(
                winner, "typical stage winner, full corner set", 0)
            typical_stage = {"start_typical_margin": round(start_typical, 6),
                             "winner_trial": check["trial"],
                             "winner_pass": check["pass"],
                             "winner_sizing": {n: winner[n]["value"]
                                               for n in names}}
            search["corners"] = corner_set + [
                c for c in dict.fromkeys(failed_at) if c not in corner_set]
            failed_at.clear()
            init, done = stage.population, check["pass"]
        for rnd in range(1, 0 if done else args.rounds + 1):
            search["best"], search["kept"] = None, 0
            result = differential_evolution(
                objective, bounds_arr, seed=args.seed + rnd - 1,
                popsize=args.popsize, maxiter=args.maxiter, polish=False,
                tol=1e-3, x0=x0, init=init if rnd == 1 else "latinhypercube",
                workers=pool.map if pool else 1,
                updating="deferred" if pool else "immediate")
            message = result.message
            winner = search["best"][1]
            already = [c for c in passed if c["sizing"] is winner]
            check = already[0] if already else full_check(
                winner, f"round {rnd} winner, full corner set", 0)
            rounds.append({"round": rnd, "corners": list(search["corners"]),
                           "winner_trial": check["trial"],
                           "winner_pass": check["pass"],
                           "winner_sizing": {n: winner[n]["value"]
                                             for n in names}})
            if check["pass"]:
                break
            # re-pick: the corners this round's failures were worst at
            for c in failed_at:
                if c not in search["corners"]:
                    search["corners"].append(c)
            failed_at.clear()
            x0 = [winner[n]["value"] for n in names]
    finally:
        if pool:
            pool.shutdown()

    try:
        # the gate on write-back: only a sizing that passed sim_pvt's own
        # run is written - the passing one with the most margin, the start
        # itself when nothing beat it
        chosen = max(passed, key=lambda c: c["margin"]) if passed else None
        improved = chosen is not None and chosen["sizing"] is not start_sizing
        if improved:
            write_sizing_yaml(target_path, chosen["sizing"])
        # and the gate itself, once more on what is now on disk: the file
        # sim_pvt will read, not a copy in memory
        on_disk = full_check(None, "on disk, full corner set", 0)
        if improved and not on_disk["pass"]:
            target_path.write_text(start_text, encoding="utf-8")
            improved = False
            on_disk = full_check(None, "restored start, full corner set", 0)
    finally:
        tsv_file.close()
    kept_final = chosen["sizing"] if improved else start_sizing
    _record_state(ws, {"trials_run": trial_counter["n"],
                       "evaluator_sha": meta["evaluator_sha"],
                       "best": {"trial": chosen["trial"] if chosen else None,
                                "score": chosen["margin"] if chosen else None}})

    payload = {
        "script": SCRIPT,
        "status": "pass" if on_disk["pass"] else "violations",
        "trials": trial_counter["n"], "start_score": round(start_score, 6),
        "start_full_corner_pass": start_check["pass"],
        "best_score": round(chosen["margin"], 6) if chosen else None,
        "improved": improved, "written": improved, "kept_sizing": kept_final,
        "typical_stage": typical_stage, "rounds": rounds,
        "full_corner_pass": on_disk["pass"],
        "full_corner_corners": on_disk["result"]["corners"],
        "full_corner_violations": on_disk["result"]["violations"],
        "tsv": str(tsv_path), "scipy_message": message,
    }
    if not on_disk["pass"]:
        payload["remediation"] = no_pass_remediation(
            [c["name"] for c in sweep], target_rel)
    return payload, args.out


def bench_fault_refusal(violations: list[dict], start_sizing: dict,
                        target_rel: str) -> dict:
    """The payload of a search refused before its first simulation:
    `violations` are sim_pvt's findings on the benches, the netlist and the
    spec alone (check_sim_pvt.sweep with simulate=False). sim_pvt reports
    them for every sizing alike, and a sizing with any violation is never
    written, so the search could only end with nothing (#561)."""
    found = sorted({f"{v['file']}: {v['kind']}" for v in violations})
    return {
        "script": SCRIPT, "status": "violations",
        "refused": "sizing_cannot_clear", "sizing_cannot_clear": found,
        "trials": 0, "improved": False, "written": False,
        "kept_sizing": start_sizing, "full_corner_pass": False,
        "full_corner_violations": violations,
        "remediation": (
            f"nothing was simulated. Found in the bench, the netlist or the "
            f"spec: {'; '.join(found)}. sim_pvt reports this for every "
            f"sizing, so no search could write a winner. {target_rel}, "
            f"trials.tsv and log/ are left as they were, from any earlier "
            f"run. Fix each one (its msg in "
            f"full_corner_violations says how), run `optimise.py start` "
            f"again (it freezes tb/), then `numeric`")}


def no_pass_remediation(corners: list[str], target_rel: str) -> str:
    """What to do after a search whose sizing on disk still fails sim_pvt."""
    return (
        f"no sizing the search found passes sim_pvt at every corner of "
        f"the spec's sweep ({', '.join(corners)}), so {target_rel} is left "
        "as it was. The rounds field lists the corners each search scored; "
        "the worst violations are in full_corner_violations. Search harder "
        "(--rounds, --maxiter, --popsize, a wider sizing range) or change "
        "the design - never the bounds")


# ------------------------------------------------------------ RTL half (M7)

RTL_SUFFIXES = (".v", ".sv")
RTL_OBJECTIVES = ("area", "slack", "power", "score")
# section 4: "trial, timestamp, target sha, each constraint's result, area,
# slack, power, score, kept, and the agent's one-line note".
CONSTRAINTS = ("lint", "sim", "formal", "seq_equiv", "synth", "ports",
               "must_keep", "timing")
# seq_equiv's own result when the prover ran out of time or could not
# model the design: the trial stands on the tests alone, and says so.
UNPROVEN = "unproven"
SEQ_EQUIV_TIMEOUT_S = 300.0
BASELINE_RTL = "baseline_rtl"
RTL_TSV_FIELDS = (["trial", "timestamp", "target_sha"] + list(CONSTRAINTS)
                  + ["area", "slack", "power", "score", "kept", "note"])
FAST_FORMAL_DEPTH = 10
DEFAULT_PATIENCE = 5
# Paths the engine itself writes while it scores a trial. The diff leaves
# them alone; everything else outside the target is reverted. optimise/
# holds the evaluator, which the hash guards instead.
ENGINE_OUTPUTS = ("log/", "synth/", "optimise/", "state_snapshots/")
ENGINE_OUTPUT_FILES = ("state.json", "state.json.lock")
GIT_ID = ["-c", "user.name=optimise.py", "-c", "user.email=optimise@localhost"]
# A wall ceiling only: a tool is ended sooner when it stops making progress
# (checklib.STALL_S).
TOOL_TIMEOUT_S = 3000.0


def is_rtl_target(target: str) -> bool:
    return target.endswith(RTL_SUFFIXES)


def _git(ws: Path, *args: str, check: bool = True) -> str:
    import subprocess
    proc = subprocess.run(["git", "-C", str(ws), *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise CheckError(f"git {' '.join(args)} failed in {ws}: "
                         f"{(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


def _ws_prefix(ws: Path) -> tuple[Path, str]:
    """(repo root, the workspace's own path inside it with a trailing /,
    or '' when the workspace IS the root)."""
    root = Path(_git(ws, "rev-parse", "--show-toplevel").strip()).resolve()
    rel = ws.resolve().relative_to(root).as_posix()
    return root, "" if rel == "." else rel + "/"


def _is_engine_output(rel: str) -> bool:
    parts = rel.split("/")
    return (rel in ENGINE_OUTPUT_FILES or rel.startswith(ENGINE_OUTPUTS)
            or "__pycache__" in parts)


def changed_paths(ws: Path) -> list[str]:
    """Workspace-relative paths git sees as changed or untracked."""
    root, prefix = _ws_prefix(ws)
    out = _git(root, "status", "--porcelain=v1", "-z", "--no-renames",
               "--untracked-files=all", "--", prefix or ".")
    paths = []
    for entry in out.split("\0"):
        if len(entry) > 3 and entry[3:].startswith(prefix):
            paths.append(entry[3 + len(prefix):])
    return sorted(set(paths))


def revert_path(ws: Path, rel: str) -> None:
    """Put one workspace path back to HEAD: restored if HEAD has it,
    deleted (and unstaged) if it is new."""
    root, prefix = _ws_prefix(ws)
    full = prefix + rel
    if _git(root, "ls-tree", "--name-only", "HEAD", "--", full).strip():
        _git(root, "checkout", "HEAD", "--", full)
    else:
        _git(root, "rm", "-q", "--cached", "--ignore-unmatch", "--", full)
        p = ws / rel
        if p.is_file() or p.is_symlink():
            p.unlink()


def revert_outside_target(ws: Path, target_rel: str) -> list[str]:
    """section 4: "diffs the tree and reverts any file other than the
    target". Returns what it reverted."""
    reverted = []
    for rel in changed_paths(ws):
        if rel == target_rel or _is_engine_output(rel):
            continue
        revert_path(ws, rel)
        reverted.append(rel)
    return reverted


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def hash_rtl_evaluator(ws: Path) -> str:
    return statelib.hash_artifact(ws / EVALUATOR_SUBDIR, "dir_text") or ""


def _load_meta(ws: Path) -> dict:
    p = ws / META_PATH
    if not p.is_file():
        raise CheckError(f"no {p} - run `optimise.py start` first")
    return json.loads(p.read_text(encoding="utf-8"))


def _save_meta(ws: Path, meta: dict) -> None:
    p = ws / META_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(meta, indent=1), encoding="utf-8")


def _record_state(ws: Path, meta: dict) -> None:
    """state.optimise, as state.py's schema names it, when the workspace
    has a state.json at all (a bare test workspace may not)."""
    if not (ws / "state.json").is_file():
        return
    import state as state_mod
    st = state_mod.State.load(ws / "state.json")
    best = meta.get("best") or {}
    st.data["optimise"] = {
        "trials": meta["trials_run"], "evaluator_sha": meta["evaluator_sha"],
        "best": {"trial": best.get("trial"), "score": best.get("score")}}
    st.save()


def _append_row(ws: Path, row: dict) -> None:
    with open(ws / TSV_PATH, "a", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=RTL_TSV_FIELDS, delimiter="\t",
                       extrasaction="ignore").writerow(row)


def sdc_text(spec: dict, ws: Path) -> str:
    """The locked clock: the spec's own period on its one domain, zero I/O
    delay. The clock period is locked, so a design cannot get faster by
    moving the goalposts (section 4). Refused for a spec with more than one
    clock domain or a design SDC (harden/constraints.sdc): harden and timing
    run on that file, written against the TT wrapper's ports, and an SDC
    built here from the spec alone would score slack against constraints
    they never use."""
    clock = spec.get("clock") or {}
    period = clock.get("period_ns")
    domains = clock.get("domains") or []
    if not period or not domains:
        raise CheckError("spec.yaml needs clock: {period_ns, domains} - the "
                         "optimise loop locks the period it scores slack at")
    design_sdc = ws / "harden" / "constraints.sdc"
    if len(domains) > 1 or design_sdc.is_file():
        raise CheckError(
            f"clock.domains {domains} with harden/constraints.sdc "
            f"{'present' if design_sdc.is_file() else 'absent'}: the RTL "
            "loop's evaluator can only constrain one clock from spec.yaml, "
            "so its slack would disagree with the design SDC harden and "
            "timing run on - optimise this block by hand against the "
            "timing gate instead")
    ports = spec.get("ports") or {}
    lines = []
    for d in domains:
        lines.append(f"create_clock -name {d} -period {period} [get_ports {d}]")
    clk = domains[0]
    for name, p in sorted(ports.items()):
        if name in domains:
            continue
        cmd = "set_input_delay" if p.get("dir") == "input" else "set_output_delay"
        lines.append(f"{cmd} 0 -clock {clk} [get_ports {{{name}}}]")
    return "\n".join(lines) + "\n"


def synth_script(top: str, rtl_rels: list[str], liberty: Path) -> str:
    """The fixed synth script: section 4's "yosys synth with the fixed
    script for cell area". Flattened so must_keep and the port list are
    read off one module; `read_liberty -lib` so a hand-instantiated cell
    (a must_keep ring) is a known black box, not an error."""
    reads = "\n".join(f"read_verilog -sv {r}" for r in rtl_rels)
    return f"""\
read_liberty -lib {liberty}
{reads}
hierarchy -check -top {top}
synth -flatten -top {top}
dfflibmap -liberty {liberty}
abc -liberty {liberty}
delete t:$scopeinfo
opt_clean
stat -liberty {liberty}
write_verilog -noattr synth/{top}.v
write_json synth/{top}.json
"""


def sta_script(top: str, liberty: Path, sdc: Path, vcd: Path | None) -> str:
    power = (f"read_vcd -scope {top} {vcd}\nreport_power -digits 8\n"
             if vcd else "")
    return f"""\
read_liberty {liberty}
read_verilog synth/{top}.v
link_design {top}
read_sdc {sdc}
report_worst_slack -max -digits 4
{power}exit
"""


def run_rtl_start(argv=None):
    ap = argparse.ArgumentParser(description="freeze the RTL evaluator")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--target", required=True, help="e.g. rtl/uart_tx.v")
    ap.add_argument("--objective", default="area", choices=RTL_OBJECTIVES)
    ap.add_argument("--trials", type=int, default=10)
    ap.add_argument("--wall", type=float, default=60.0, help="minutes")
    ap.add_argument("--patience", type=int, default=DEFAULT_PATIENCE,
                    help="stop after this many non-improving trials in a row")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)

    import shutil
    import check_synth
    ws = Path(args.workspace)
    target_rel = Path(args.target).as_posix()
    target = ws / target_rel
    if not target.is_file():
        raise CheckError(f"no target file at {target}")
    if not target_rel.startswith("rtl/"):
        raise CheckError(f"the target must be one file under rtl/, not "
                         f"{target_rel}")
    _git(ws, "ls-files", "--error-unmatch", "--", target_rel)
    dirty = [p for p in changed_paths(ws) if not _is_engine_output(p)]
    if dirty:
        raise CheckError(
            "the workspace has uncommitted changes the loop's diff would "
            f"revert: {', '.join(dirty[:10])} - commit or stash them first")

    spec_path = ws / "spec" / "spec.yaml"
    spec = speclib.load_spec(spec_path)
    top = spec.get("top")
    if not top:
        raise CheckError("spec.yaml has no 'top'")
    if not spec.get("ports"):
        raise CheckError("spec.yaml has no 'ports' - the loop locks the port "
                         "list, so it needs one")
    # #63: a spec harden builds (tt_pins) is scored on LibreLane's own
    # synthesis and pre-PnR STA, the netlist and clock harden builds from
    recipe = check_synth.recipe(spec)
    try:
        sdc = sdc_text(spec, ws)
    except CheckError:
        if recipe != "librelane":
            raise
        # LibreLane's STA runs on harden/constraints.sdc itself; with no
        # spec-only SDC there is no power figure, and a power objective is
        # refused below when the baseline has none
        sdc = None
    rtl_rels = sorted(p.relative_to(ws).as_posix()
                      for p in (ws / "rtl").iterdir()
                      if p.is_file() and p.suffix in RTL_SUFFIXES)
    # the same liberty the synth gate picks for this spec (check_synth
    # choose_std_cell), so a trial's area is the area synth will report
    liberty = check_synth.liberty_path(check_synth.toolchain_root(),
                                       check_synth.choose_std_cell(spec))
    if not liberty.is_file():
        raise CheckError(f"liberty file not found: {liberty}")

    # section 4: the synth script, the liberty path, the SDC with the
    # spec's clock, the visible tests, the formal properties, the holdout
    # hash and the port list, copied into optimise/evaluator/ and hashed.
    ev = ws / EVALUATOR_SUBDIR
    shutil.rmtree(ev, ignore_errors=True)
    ev.mkdir(parents=True)
    shutil.copy2(spec_path, ev / "spec.yaml")
    for sub in ("tb", "formal"):
        if (ws / sub).is_dir():
            shutil.copytree(ws / sub, ev / sub,
                            ignore=shutil.ignore_patterns("__pycache__"))
    allow = ws / "rtl" / "lint_allow.yaml"
    if allow.is_file():
        shutil.copy2(allow, ev / "lint_allow.yaml")
    (ev / "synth.ys").write_text(synth_script(top, rtl_rels, liberty),
                                 encoding="utf-8")
    if sdc is not None:
        (ev / "design.sdc").write_text(sdc, encoding="utf-8")
    if recipe == "librelane":
        # the harden inputs LibreLane's synthesis and STA read, frozen with
        # the rest so an edit to them mid-loop aborts it
        import ttlib
        for name in (ttlib.HARDEN_OVERRIDE_NAME, ttlib.HARDEN_SDC_NAME):
            src = ws / "harden" / name
            if src.is_file():
                (ev / "harden").mkdir(exist_ok=True)
                shutil.copy2(src, ev / "harden" / name)
    (ev / "liberty.json").write_text(json.dumps(
        {"path": str(liberty),
         "sha256": hashlib.sha256(liberty.read_bytes()).hexdigest()},
        indent=1), encoding="utf-8")
    (ev / "ports.json").write_text(json.dumps(spec["ports"], indent=1,
                                              sort_keys=True), encoding="utf-8")
    (ev / "must_keep.json").write_text(json.dumps(
        list(spec.get("must_keep") or [])), encoding="utf-8")
    holdout_sha = statelib.hash_artifact(ws / "holdout", "dir_text") \
        if (ws / "holdout").is_dir() else None
    (ev / "holdout.json").write_text(json.dumps(
        {"dir_sha": holdout_sha}), encoding="utf-8")
    # #85: the starting RTL, frozen, is what every trial is proved
    # sequentially equivalent to
    (ev / BASELINE_RTL / "rtl").mkdir(parents=True)
    for rel in rtl_rels:
        shutil.copy2(ws / rel, ev / BASELINE_RTL / rel)
    (ev / "profile.json").write_text(json.dumps(
        {"objective": args.objective, "target": target_rel, "top": top,
         "rtl": rtl_rels, "fast_formal_depth": FAST_FORMAL_DEPTH,
         "recipe": recipe,
         "seq_equiv_timeout_s": SEQ_EQUIV_TIMEOUT_S},
        indent=1), encoding="utf-8")

    meta = {"kind": "rtl", "target": target_rel, "objective": args.objective,
            "evaluator_sha": hash_rtl_evaluator(ws),
            "trials_limit": args.trials, "wall_min": args.wall,
            "patience": args.patience, "started_at": time.time(),
            "trials_run": 0, "since_improved": 0, "aborted": None,
            "stopped": None, "baseline": None, "best": None, "kept": [],
            "start_commit": _git(ws, "rev-parse", "HEAD").strip()}
    tsv_path = ws / TSV_PATH
    with open(tsv_path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f, delimiter="\t").writerow(RTL_TSV_FIELDS)

    # Trial 0 is the starting RTL, scored the same way as every trial after
    # it: the baseline a kept trial must beat.
    result = evaluate_rtl(ws, meta)
    if not result["passed"]:
        _append_row(ws, _row(0, target, result, False, "baseline"))
        failing = [c for c in CONSTRAINTS if result["constraints"][c] != "pass"]
        raise CheckError(
            "the starting RTL fails the loop's constraints "
            f"({', '.join(failing)}{': ' if result['detail'] else ''}"
            f"{'; '.join(result['detail'])}) - run the gates and fix it "
            "before optimising working code")
    if args.objective in ("power", "score") and result["power"] is None:
        raise CheckError(f"objective {args.objective} needs a power figure "
                         "and the baseline produced none")
    base = {"trial": 0, "score": result["score"], "area": result["area"],
            "slack": result["slack"], "power": result["power"],
            "target_sha": file_sha(target), "commit": meta["start_commit"]}
    meta["baseline"] = dict(base)
    meta["best"] = dict(base)
    _append_row(ws, _row(0, target, result, True, "baseline"))
    _save_meta(ws, meta)
    _record_state(ws, meta)
    payload = {"script": SCRIPT, "status": "pass", "meta": meta,
               "baseline": result}
    return payload, args.out


def _row(trial: int, target: Path, result: dict, kept: bool, note: str,
         sha: str | None = None) -> dict:
    def fmt(v):
        return "" if v is None else float(f"{v:.8g}")
    row = {"trial": trial, "timestamp": round(time.time(), 3),
           "target_sha": sha or (file_sha(target) if target.is_file() else ""),
           "area": fmt(result.get("area")), "slack": fmt(result.get("slack")),
           "power": fmt(result.get("power")), "score": fmt(result.get("score")),
           "kept": kept, "note": " ".join(str(note).split())}
    row.update(result.get("constraints") or {})
    return row


def _eval_workspace(ws: Path, profile: dict) -> Path:
    """A scratch workspace built from the frozen evaluator plus the
    workspace's current RTL: what every constraint and the metric score.
    formal runs in the bounded fast profile (depth capped)."""
    import shutil
    import yaml
    import yamlio
    ev = ws / EVALUATOR_SUBDIR
    ew = ws / "log" / "optimise" / "evalws"
    shutil.rmtree(ew, ignore_errors=True)
    (ew / "spec").mkdir(parents=True)
    (ew / "rtl").mkdir()
    (ew / "synth").mkdir()
    spec = yamlio.safe_load((ev / "spec.yaml").read_text(encoding="utf-8"))
    formal = dict(spec.get("formal") or {})
    formal["depth"] = min(int(formal.get("depth", FAST_FORMAL_DEPTH)),
                          int(profile["fast_formal_depth"]))
    # the fast screen's covers run at the capped depth too, never a deep
    # formal.cover_depth meant for the real formal gate
    formal.pop("cover_depth", None)
    spec["formal"] = formal
    # a macro's files are named relative to the workspace; the scratch
    # workspace has none of them, so LibreLane is pointed at the real ones
    for m in spec.get("macros") or []:
        if isinstance(m, dict) and isinstance(m.get("files"), dict):
            m["files"] = {k: str((ws / v).resolve())
                          for k, v in m["files"].items()}
    (ew / "spec" / "spec.yaml").write_text(yaml.safe_dump(spec, sort_keys=False),
                                           encoding="utf-8")
    for rel in profile["rtl"]:
        src = ws / rel
        if src.is_file():
            shutil.copy2(src, ew / rel)
    if (ev / "lint_allow.yaml").is_file():
        shutil.copy2(ev / "lint_allow.yaml", ew / "rtl" / "lint_allow.yaml")
    for sub in ("tb", "formal", "harden"):
        if (ev / sub).is_dir():
            shutil.copytree(ev / sub, ew / sub)
    return ew


def _gate_status(mod, ew: Path, detail: list | None = None,
                 fail_on=("error",)) -> str:
    """One constraint as a gate: pass, fail, or error (it did not run -
    a refusal, never a pass). Failing messages go on `detail`."""
    detail = [] if detail is None else detail
    try:
        payload, _ = mod.run(["--workspace", str(ew)])
    except Exception as exc:  # noqa: BLE001 - a gate that did not run fails
        detail.append(f"{mod.SCRIPT}: {exc}"[:400])
        return "error"
    bad = [v for v in payload.get("violations", [])
           if v.get("severity") in fail_on]
    detail += [f"{mod.SCRIPT}: {v.get('msg') or v.get('message')}"[:400]
               for v in bad[:5]]
    return "fail" if bad else "pass"


def run_constraints(ew: Path, detail: list) -> dict:
    """lint, sim, formal (bounded) on the scratch workspace, in that order;
    the first failure skips the rest."""
    import check_formal
    import check_lint
    import check_sim
    out = {}
    for name, mod in (("lint", check_lint), ("sim", check_sim),
                      ("formal", check_formal)):
        if any(v != "pass" for v in out.values()):
            out[name] = "skipped"
            continue
        out[name] = _gate_status(mod, ew, detail)
    return out


def _run_tool(ew: Path, *cmd: str, stdout_only: bool = False) -> str:
    import subprocess
    try:
        proc = checklib.run_tool([str(sim_run.EDA_BIN), *cmd], cwd=str(ew),
                                 capture_output=True, text=True,
                                 encoding="utf-8", errors="replace",
                                 wall=TOOL_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise CheckError(f"eda {cmd[0]} {checklib.timeout_why(exc)}: "
                         f"{exc}") from exc
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0:
        raise CheckError(f"eda {cmd[0]} exited {proc.returncode}: "
                         f"{output[-1500:]}")
    return proc.stdout if stdout_only else output


def port_mismatch(netlist_json: dict, top: str, ports: dict) -> list[str]:
    mod = (netlist_json.get("modules") or {}).get(top) or {}
    got = {name: (p.get("direction"), len(p.get("bits") or []))
           for name, p in (mod.get("ports") or {}).items()}
    want = {name: (p.get("dir"), int(p.get("width", 1)))
            for name, p in ports.items()}
    diffs = []
    for name in sorted(set(got) | set(want)):
        if got.get(name) != want.get(name):
            diffs.append(f"{name}: want {want.get(name)}, got {got.get(name)}")
    return diffs


def run_metric(ew: Path, ev: Path, profile: dict, with_power: bool) -> dict:
    """yosys with the fixed script (area, ports, must_keep, synth
    findings), then OpenSTA with the fixed SDC (worst setup slack) and,
    with activity from the fixed testbench's own waves, power."""
    import re
    import check_synth
    import cocotblib
    top = profile["top"]
    liberty = Path(json.loads((ev / "liberty.json").read_text())["path"])
    out: dict = {"area": None, "slack": None, "power": None, "detail": []}
    import shutil
    shutil.copy2(ev / "synth.ys", ew / "synth.ys")
    ys = _run_tool(ew, "yosys", "-q", "-l", "synth.log", "-s", "synth.ys")
    ys = (ew / "synth.log").read_text(encoding="utf-8", errors="replace") \
        if (ew / "synth.log").is_file() else ys
    findings = []
    if check_synth.LOOP_RE.search(ys):
        findings.append("combinational loop")
    try:
        cells = check_synth.cell_histogram(ys)
    except CheckError:
        cells = {}
    if not cells:
        findings.append("empty netlist")
    findings += [f"unmapped {c}" for c in cells if c.startswith("$")]
    findings += [f"latch {c}" for c in cells if check_synth.LATCH_RE.search(c)]
    m = None
    for m in check_synth.AREA_RE.finditer(ys):
        pass
    if m is None:
        raise CheckError("no 'Chip area' line in the fixed synth script's log")
    out["area"] = float(m.group(2))
    out["synth"] = "fail" if findings else "pass"
    out["detail"] += findings

    nl = json.loads((ew / "synth" / f"{top}.json").read_text(encoding="utf-8"))
    ports = json.loads((ev / "ports.json").read_text(encoding="utf-8"))
    pdiff = port_mismatch(nl, top, ports)
    out["ports"] = "fail" if pdiff else "pass"
    out["detail"] += [f"port {d}" for d in pdiff]
    keep = json.loads((ev / "must_keep.json").read_text(encoding="utf-8"))
    missing = must_keep_missing(nl, top, keep)
    out["must_keep"] = "fail" if missing else "pass"
    out["detail"] += [f"must_keep {n} removed" for n in missing]

    if not (ev / "design.sdc").is_file():
        # a librelane-recipe evaluator without a spec-built SDC (several
        # domains or a harden/constraints.sdc): slack comes from LibreLane's
        # STA (run_librelane_metric), and there is no power figure
        return out
    vcd = None
    if with_power:
        build = ew / "log" / "power_build"
        tb = ew / "tb"
        cocotblib.run_cocotb(build, tb, [ew / r for r in profile["rtl"]],
                             top, cocotblib.test_modules(tb),
                             ew / "log" / "power_results.xml", waves=True)
        fst = build / f"{top}.fst"
        if fst.is_file():
            vcd = ew / "log" / "activity.vcd"
            vcd.write_text(_run_tool(ew, "fst2vcd", str(fst), stdout_only=True),
                           encoding="utf-8")
    (ew / "sta.tcl").write_text(sta_script(top, liberty, ev / "design.sdc",
                                           vcd), encoding="utf-8")
    sta = _run_tool(ew, "sta", "-no_splash", "-exit", "sta.tcl")
    sm = re.search(r"worst slack\s+(?:max\s+)?(-?[0-9.]+(?:e-?[0-9]+)?)", sta)
    if not sm:
        raise CheckError(f"OpenSTA printed no worst slack: {sta[-1500:]}")
    out["slack"] = float(sm.group(1))
    if vcd is not None:
        pm = re.search(r"^Total\s+\S+\s+\S+\s+\S+\s+([0-9.eE+-]+)", sta, re.M)
        if pm:
            out["power"] = float(pm.group(1))
    return out


def run_librelane_metric(ew: Path) -> dict:
    """#63: the synth gate's own LibreLane run (Yosys.Synthesis with the
    block's resolved config, then OpenSTA pre-PnR) on the scratch
    workspace: area and cell count are its stat.json's, slack is the worst
    setup slack at the synthesis liberty's own corner, the corner whose
    miss the synth gate fails. Every other error the gate reports fails
    `synth`, or `must_keep` for a removed cell; synth_setup_unmet is left
    to `timing`, which is ignored when slack is the objective."""
    import check_synth
    payload, _ = check_synth.run(["--workspace", str(ew)])
    errors = [v for v in payload.get("violations", [])
              if v.get("severity") == "error"]
    nominal = f"nom_{payload['std_cell']['corner']}"
    corners = payload.get("corners") or {}
    slack = (corners.get(nominal) or {}).get("setup_ws")
    if slack is None or payload.get("area") is None:
        bad = "; ".join(str(v.get("msg"))[:300] for v in errors[:3])
        raise CheckError(f"LibreLane's synthesis gave no area or no setup "
                         f"slack at {nominal}" + (f": {bad}" if bad else ""))
    keep = [v for v in errors if v.get("kind") == "must_keep_removed"]
    other = [v for v in errors
             if v.get("kind") not in ("synth_setup_unmet",
                                      "must_keep_removed")]
    return {"area": float(payload["area"]), "slack": float(slack),
            "cell_count": payload.get("cell_count"), "corners": corners,
            "synth": "fail" if other else "pass",
            "must_keep": "fail" if keep else "pass",
            "detail": [f"check_synth: {v.get('msg')}"[:400]
                       for v in (other + keep)[:5]]}


def objective_score(objective: str, r: dict, baseline: dict | None) -> float | None:
    """Higher is better. area and power are minimised, slack maximised;
    score is the mean of area and power relative to the baseline."""
    if objective == "area":
        return -r["area"] if r.get("area") is not None else None
    if objective == "slack":
        return r.get("slack")
    if objective == "power":
        return -r["power"] if r.get("power") is not None else None
    if r.get("area") is None or r.get("power") is None:
        return None
    base = baseline or r
    return -0.5 * (r["area"] / base["area"] + r["power"] / base["power"])


def _ok(status: str) -> bool:
    """A constraint that lets a trial stand."""
    return status in ("pass", UNPROVEN)


def run_seq_equiv(ew: Path, ev: Path, profile: dict, detail: list) -> str:
    """#85: the trial's RTL against the frozen baseline, sequentially, at
    the spec's ports from reset (seqequivlib). pass: proved equivalent;
    fail: a counterexample (its port, clock and trace go on `detail`);
    UNPROVEN: the prover could not decide, so the tests alone stand."""
    import yamlio
    import seqequivlib
    base = ev / BASELINE_RTL
    if not base.is_dir():
        detail.append("seq_equiv: no frozen baseline RTL (an evaluator "
                      "from before #85) - not proved, tests alone")
        return UNPROVEN
    spec = yamlio.safe_load((ev / "spec.yaml").read_text(encoding="utf-8"))
    ref = [base / r for r in profile["rtl"] if (base / r).is_file()]
    uut = [ew / r for r in profile["rtl"] if (ew / r).is_file()]
    v = seqequivlib.prove(
        spec, profile["top"], ref, uut, ew / "log" / "seq_equiv",
        float(profile.get("seq_equiv_timeout_s", SEQ_EQUIV_TIMEOUT_S)))
    if v["verdict"] == "equivalent":
        return "pass"
    if v["verdict"] == "different":
        detail.append(f"seq_equiv: {v['why']}")
        return "fail"
    detail.append(f"seq_equiv: {v['why']} - tests alone")
    return UNPROVEN


def evaluate_rtl(ws: Path, meta: dict) -> dict:
    """Constraints, then (only if they pass) the metric. `passed` means
    every constraint passed; correctness is never a weighted term."""
    ev = ws / EVALUATOR_SUBDIR
    profile = json.loads((ev / "profile.json").read_text(encoding="utf-8"))
    ew = _eval_workspace(ws, profile)
    detail: list = []
    cons = run_constraints(ew, detail)
    for c in CONSTRAINTS:
        cons.setdefault(c, "skipped")
    result = {"constraints": cons, "area": None, "slack": None, "power": None,
              "score": None, "detail": detail, "passed": False}
    if any(cons[c] != "pass" for c in ("lint", "sim", "formal")):
        return result
    # trial 0 is the baseline itself
    cons["seq_equiv"] = ("pass" if meta.get("baseline") is None
                         else run_seq_equiv(ew, ev, profile, detail))
    if not _ok(cons["seq_equiv"]):
        return result
    objective = meta["objective"]
    try:
        m = run_metric(ew, ev, profile, with_power=True)
        if profile.get("recipe") == "librelane":
            # #63: area, slack and the cell count are LibreLane's; the
            # generic run still locks the block's ports and gives power
            ll = run_librelane_metric(ew)
            m["detail"] = m["detail"] + ll["detail"]
            for c in ("synth", "must_keep"):
                m[c] = "fail" if "fail" in (m[c], ll[c]) else "pass"
            m.update(area=ll["area"], slack=ll["slack"],
                     cell_count=ll["cell_count"], corners=ll["corners"])
    except Exception as exc:  # noqa: BLE001 - a metric that did not run fails
        cons["synth"] = "error"
        result["detail"].append(f"metric: {exc}")
        return result
    for c in ("synth", "ports", "must_keep"):
        cons[c] = m[c]
    # Slack is a constraint unless it is the objective: a smaller design
    # that misses the locked clock is not a better one.
    cons["timing"] = ("pass" if objective == "slack" or m["slack"] >= 0
                      else "fail")
    result.update(area=m["area"], slack=m["slack"], power=m["power"],
                  detail=detail + m["detail"])
    for k in ("cell_count", "corners"):
        if k in m:
            result[k] = m[k]
    result["score"] = objective_score(objective, m, meta.get("baseline"))
    result["passed"] = all(_ok(cons[c]) for c in CONSTRAINTS) \
        and result["score"] is not None
    return result


def stop_reason(meta: dict) -> str | None:
    if meta["trials_run"] >= meta["trials_limit"]:
        return f"trials: {meta['trials_run']} of {meta['trials_limit']} run"
    if time.time() - meta["started_at"] >= meta["wall_min"] * 60:
        return f"wall: {meta['wall_min']} min budget spent"
    if meta["since_improved"] >= meta["patience"]:
        return f"patience: {meta['since_improved']} non-improving in a row"
    return None


def run_trial(argv=None):
    ap = argparse.ArgumentParser(description="score one optimiser change")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--note", required=True,
                    help="the optimiser's one-line note for the TSV row")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)

    ws = Path(args.workspace)
    meta = _load_meta(ws)
    if meta.get("kind") != "rtl":
        raise CheckError("`trial` scores an RTL loop; this workspace's "
                         "optimise run is a sizing search (use `numeric`)")
    if meta.get("aborted"):
        raise CheckError(f"this loop was aborted ({meta['aborted']}) - "
                         "re-run `optimise.py start`")
    if meta.get("stopped") or meta.get("finished"):
        raise CheckError(f"this loop has stopped ({meta.get('stopped')}) - "
                         "run `optimise.py finish`")
    target_rel = meta["target"]
    target = ws / target_rel
    head = _git(ws, "rev-parse", "HEAD").strip()
    expect = meta["kept"][-1]["commit"] if meta["kept"] else meta["start_commit"]
    trial_n = meta["trials_run"] + 1

    reverted = revert_outside_target(ws, target_rel)
    if head != expect:
        _git(ws, "checkout", "HEAD", "--", target_rel)
        meta["aborted"] = f"HEAD moved to {head[:12]} outside the loop"
        _save_meta(ws, meta)
        raise CheckError(f"HEAD is {head[:12]}, not the loop's {expect[:12]} "
                         "- something committed outside the loop; aborted")

    # section 4: "re-hashes the evaluator and aborts on a mismatch".
    ev_sha = hash_rtl_evaluator(ws)
    if ev_sha != meta["evaluator_sha"]:
        _git(ws, "checkout", "HEAD", "--", target_rel)
        meta["aborted"] = "evaluator hash mismatch"
        meta["trials_run"] = trial_n
        _append_row(ws, _row(trial_n, target, {}, False,
                             f"ABORTED: evaluator changed; {args.note}"))
        _save_meta(ws, meta)
        _record_state(ws, meta)
        raise CheckError(
            f"the frozen evaluator changed (was {meta['evaluator_sha'][:16]}, "
            f"now {ev_sha[:16]}); the target was reverted and the loop "
            "aborted - re-run `optimise.py start`")

    changed = target_rel in changed_paths(ws)
    trial_sha = file_sha(target) if target.is_file() else ""
    if not changed:
        result = {"constraints": {c: "skipped" for c in CONSTRAINTS},
                  "passed": False, "score": None}
        note = f"no change to the target; {args.note}"
    else:
        result = evaluate_rtl(ws, meta)
        note = args.note
    best = meta["best"]
    kept = bool(result["passed"] and result["score"] > best["score"])
    if kept:
        _git(ws, *GIT_ID, "commit", "-q", "-m",
             f"optimise trial {trial_n}: {args.note}", "--", target_rel)
        commit = _git(ws, "rev-parse", "HEAD").strip()
        entry = {"trial": trial_n, "score": result["score"],
                 "area": result["area"], "slack": result["slack"],
                 "power": result["power"], "target_sha": file_sha(target),
                 "commit": commit}
        meta["kept"].append(entry)
        meta["best"] = dict(entry)
        meta["since_improved"] = 0
    else:
        _git(ws, "checkout", "HEAD", "--", target_rel)
        meta["since_improved"] += 1
        if changed and not result["passed"]:
            failing = [c for c in CONSTRAINTS
                       if result["constraints"][c] not in ("pass", "skipped",
                                                           UNPROVEN)]
            note = f"rejected ({', '.join(failing)}); {note}"
    if reverted:
        note += f" [reverted outside target: {', '.join(reverted)}]"
    meta["trials_run"] = trial_n
    _append_row(ws, _row(trial_n, target, result, kept, note, sha=trial_sha))
    meta["stopped"] = stop_reason(meta)
    _save_meta(ws, meta)
    _record_state(ws, meta)
    payload = {"script": SCRIPT, "status": "pass", "trial": trial_n,
               "kept": kept, "reverted_outside_target": reverted,
               "constraints": result["constraints"],
               "area": result.get("area"), "slack": result.get("slack"),
               "power": result.get("power"), "score": result.get("score"),
               "best": meta["best"], "detail": result.get("detail", []),
               "stop": meta["stopped"], "tsv": str(ws / TSV_PATH)}
    return payload, args.out


def full_gates(ws: Path, detail: list) -> dict:
    """section 4: "On the winner the full gates run: holdout, formal
    without the bound, mutate" - the real gate scripts on the real
    workspace, at the spec's own depth. Failing messages go on `detail`."""
    import check_formal
    import check_holdout
    import check_mutate
    return {name: _gate_status(mod, ws, detail)
            for name, mod in (("holdout", check_holdout),
                              ("formal", check_formal),
                              ("mutate", check_mutate))}


def run_finish(argv=None):
    ap = argparse.ArgumentParser(description="full gates on the winner")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)

    ws = Path(args.workspace)
    meta = _load_meta(ws)
    if meta.get("kind") != "rtl":
        raise CheckError("`finish` closes an RTL loop")
    if meta.get("aborted"):
        raise CheckError(f"this loop was aborted ({meta['aborted']})")
    target_rel = meta["target"]
    target = ws / target_rel
    revert_outside_target(ws, target_rel)
    _git(ws, "checkout", "HEAD", "--", target_rel)
    ev = ws / EVALUATOR_SUBDIR
    frozen = json.loads((ev / "holdout.json").read_text(encoding="utf-8"))
    now = statelib.hash_artifact(ws / "holdout", "dir_text") \
        if (ws / "holdout").is_dir() else None
    if frozen["dir_sha"] != now:
        raise CheckError("holdout/ changed since `start` - the winner "
                         "cannot be judged against a different holdout")

    # The winner first, then each earlier kept trial, then the baseline:
    # a winner that fails is discarded and the last passing trial restored.
    candidates = list(reversed(meta["kept"])) + [meta["baseline"]]
    tried = []
    chosen = None
    for cand in candidates:
        _git(ws, "checkout", cand["commit"], "--", target_rel)
        detail: list = []
        gates = full_gates(ws, detail)
        ok = all(v == "pass" for v in gates.values())
        tried.append({"trial": cand["trial"], "gates": gates, "passed": ok,
                      "detail": detail})
        _append_row(ws, _row(
            cand["trial"], target, {}, ok,
            "full gates on trial {}: {}".format(cand["trial"], " ".join(
                f"{k}={v}" for k, v in gates.items()))))
        if ok:
            chosen = cand
            break
    if chosen is None:
        _git(ws, "checkout", "HEAD", "--", target_rel)
    elif target_rel in changed_paths(ws):
        _git(ws, *GIT_ID, "commit", "-q", "-m",
             f"optimise: restore trial {chosen['trial']} - later winner "
             "failed the full gates", "--", target_rel)
    meta["finished"] = {"winner": chosen, "tried": tried}
    meta["stopped"] = meta.get("stopped") or "finished"
    _save_meta(ws, meta)
    _record_state(ws, meta)
    payload = {"script": SCRIPT,
               "status": "pass" if chosen is not None else "violations",
               "winner": chosen, "tried": tried,
               "discarded": [t["trial"] for t in tried if not t["passed"]],
               "baseline": meta["baseline"], "tsv": str(ws / TSV_PATH)}
    return payload, args.out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("start", "numeric", "trial", "finish"):
        sub.add_parser(name)
    ns, rest = ap.parse_known_args(argv)

    checklib.utf8_stdout()
    try:
        if ns.cmd == "start":
            tgt = argparse.ArgumentParser(add_help=False)
            tgt.add_argument("--target", default="")
            known, _ = tgt.parse_known_args(rest)
            payload, out = (run_rtl_start(rest) if is_rtl_target(known.target)
                            else run_start(rest))
        elif ns.cmd == "trial":
            payload, out = run_trial(rest)
        elif ns.cmd == "finish":
            payload, out = run_finish(rest)
        else:
            payload, out = run_numeric(rest)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"script": SCRIPT, "status": "error",
                          "error": f"{type(exc).__name__}: {exc}",
                          "remediation": str(exc)}))
        return 2
    text = json.dumps(payload, indent=1, default=str)
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(text, encoding="utf-8")
    else:
        print(text)
    return 0 if payload.get("status") == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
