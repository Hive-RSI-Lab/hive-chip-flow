"""fix_dispatch.py - turn a failed gate into fixer work orders.

Ported from /hwde's scripts/fix_dispatch.py (docs/design.md 1.3), domain
swapped: the uniform fix-loop protocol is unchanged (a gate fails -> cluster
the failing findings, cluster_violations.py -> ONE fixer agent per cluster,
where clusters don't share a file they may run in parallel -> fixers edit
via scripts only -> re-run the gate), but the fixer taxonomy is chip-flow's
own (rtl/testbench/holdout_stimulus/formal/synth/harden/layout/sizing/
review, docs/design.md 1.9's agent roles) instead of PCB's (router/placement/plane/silk/...), and
"region" (a board bbox) is gone - clusters key on (file, module, kind).

DOMAINS' `scripts` lists are placeholders at M1: the skill directories that
would hold rtl-writer/fixer/etc. agents and their real tool scripts do not
exist yet (docs/design.md, "### M1." - "No skill directories"). Each lists
the engine scripts a fixer in that domain can already reach; a skill
milestone (M2+) adds the real per-domain tool as it lands.

CLI: fix_dispatch.py --input gate_result.json --workspace WS
       [--out-dir DIR] [--state state.json] [--out summary.json]
Exit: 0 nothing to dispatch, 1 orders written (work to do), 2 error.

Work order shape (log/workorders/wo-<id>.json):
    {"id", "gate", "phase", "workspace", "fixer", "role_prompt",
     "allowed_scripts": [...], "guidance": [...], "remediations": [...],
     "cluster": {file, module, kinds, checks, severity, count, violations[]},
     "info_context": [{same shape as cluster, below the gate's own
       fail_severities}, ...] - context only, never its own issue or order
       (see run()'s failing_clusters/info_clusters split: an issue closes
       by re-running the gate, and a below-fail-severity finding never made
       it fail in the first place),
     "artifacts": {name: path...},
     "sensitivity": [{measure, corner, condition?, value, bound, top: [3
       sensitivity.py entries], unranked, report} or {measure, corner,
       error}] - sizing orders with sim_bound_fail findings and a
       sizing/sizing.yaml only (#104; --no-sensitivity skips it),
     "mismatch": [{measure, corner, value, bound, sigma, k_sigma, top: [3
       sensitivity.py --mismatch devices], unranked, global, report} or
       {measure, corner, error}] - the same orders' yield_below_spec and
       sigma_above_spec findings (#386; --no-sensitivity skips it too),
     "scope":
     "fix ONLY the findings in `cluster`; do not touch unrelated files"}
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ENGINE = SCRIPTS.parent
sys.path.insert(0, str(ENGINE / "lib"))
sys.path.insert(0, str(SCRIPTS))

import checklib  # noqa: E402
import cluster_violations  # noqa: E402
from checklib import CheckError  # noqa: E402

SCRIPT = "fix_dispatch"

# Per-domain script whitelists (the prompt lists the scripts the agent may
# use, in order of preference) and the load-bearing guidance lines.
DOMAINS: dict[str, dict] = {
    "rtl": {
        "scripts": ["engine/scripts/gate.py", "engine/scripts/state.py"],
        "guidance": [
            "Edit rtl/ only; re-run the failed gate (lint/sim/mutate/formal/"
            "cover/synth as applicable) when done.",
            "A finding from `mutate` means the TESTBENCH missed something, "
            "not the RTL - route mutate failures to the testbench domain "
            "instead of editing rtl/ to satisfy a weak test.",
        ],
    },
    "testbench": {
        "scripts": ["engine/scripts/gate.py", "engine/scripts/state.py"],
        "guidance": [
            "Edit tb/ (and the reference model it scores against) only; a "
            "mutate survivor names the mutant class the test must now kill.",
        ],
    },
    "holdout_stimulus": {
        "scripts": ["engine/scripts/check_holdout_edit.py",
                    "engine/scripts/gate.py", "engine/scripts/state.py"],
        "guidance": [
            "A held-out test died in its own stimulus code (a tb/ helper it "
            "imports changed shape, a call it makes no longer fits) before "
            "any assert judged the design. Edit holdout/ stimulus and "
            "helper calls only: never an assert, a check_*/expect_* call, "
            "a bound, an expected value, a decorator or a `# req:` tag.",
            "Before declaring the edit, run check_holdout_edit.py "
            "--workspace <ws> --baseline <the pre-fix snapshot label>; "
            "declare it with `state.py edit --class holdout_stimulus_edit "
            "--baseline <label>`, which refuses the same edits. If the "
            "failure is not a stimulus fault after all, change nothing and "
            "say so, and the order is escalated for triage.",
        ],
    },
    "formal": {
        "scripts": ["engine/scripts/gate.py", "engine/scripts/state.py"],
        "guidance": [
            "Edit formal/*.sv, or spec/spec.yaml's own 'formal: {depth}' "
            "key ONLY (M5: 'widen the induction depth' has to mean editing "
            "this field - depth is not a property-file concept - so this "
            "domain's scope explicitly includes it; nothing else in "
            "spec.yaml). A bounded-not-proven or cover_not_reached result "
            "names the depth reached - widen it, or fix the property "
            "itself, never loosen either to make the gate pass.",
        ],
    },
    "synth": {
        "scripts": ["engine/scripts/gate.py", "engine/scripts/state.py"],
        "guidance": [
            "A synth finding (latch, unmapped cell, combinational loop) is "
            "almost always an RTL defect surfacing late - fix rtl/ and "
            "re-run synth, don't hand-edit the netlist.",
        ],
    },
    "harden": {
        "scripts": ["engine/scripts/jobs.py", "engine/scripts/state.py"],
        "guidance": [
            "harden/timing/drc/lvs/glsim/precheck findings on the hardened "
            "design: set LibreLane keys in harden/config.override.json "
            "(never harden/config.json, which harden regenerates) or fix "
            "the RTL, then re-run the "
            "harden job (jobs.py start --gate harden) - it can take a "
            "while, so re-check with jobs.py status rather than blocking.",
        ],
    },
    "layout": {
        "scripts": ["engine/scripts/layout_gen.py", "engine/scripts/gate.py",
                    "engine/scripts/state.py"],
        "guidance": [
            "Edit the layout GENERATOR code (layout/gen_<block>.py), never "
            "the GDS by hand - there is no analog autorouter here.",
            "drc/lvs/pex_sim/em_ir each regenerate the GDS from the generator on "
            "every run; an LVS mismatch is fixed in the generator to match "
            "netlist/ and sizing/, never the other way round.",
        ],
    },
    "sizing": {
        "scripts": ["engine/scripts/gate.py", "engine/scripts/state.py"],
        "guidance": [
            "Edit sizing/sizing.yaml within its declared bounds, or a "
            "device's value in netlist/ when the block has no sizing.yaml "
            "entry for it; never tb/ or a .bounds.json. A bench_strength "
            "survivor means the BOUNDS are too wide, not the sizing - "
            "route it to the testbench domain instead.",
        ],
    },
    "netlist": {
        "scripts": ["engine/scripts/gate.py", "engine/scripts/state.py"],
        "guidance": [
            "Edit netlist/*.cir only (a model, a connection, a missing "
            "device); declare netlist_edit, which re-runs every analog "
            "gate. Never touch tb/ to make a convergence error go away.",
        ],
    },
    "review": {
        "scripts": ["engine/scripts/state.py"],
        "guidance": [
            "No script owns this finding kind - triage: either identify "
            "the right domain and say so, or escalate to a human with a "
            "one-paragraph explanation.",
        ],
    },
}

SIDECARS = ["spec/spec.yaml"]

# The role prompt a work order names, per skill and fixer domain; any pair
# not listed gets the skill's generic `fixer`. /ade splits the fixer roster
# three ways (docs/design.md 1.9, 5): layout findings go to the layout-fixer
# (generator code only), bench findings to the bench-writer (a
# bench_strength survivor is the BENCH's fault, like a mutate survivor), and
# everything else to the fixer. /vde sends every testbench order (every
# mutate survivor, every requirement-coverage gap) and every held-out
# stimulus fault (the tb-writer wrote holdout/) to the tb-writer in
# work-order mode (skills/vde/SKILL.md, fix loop step 4), every formal
# order (a failed or bounded property, an unreached cover, a formal depth
# to set) to the property-writer in work-order mode - its prompt is the one
# that may edit formal/* and spec.yaml's `formal:` key - and rtl/synth/
# harden/review to the fixer. /msde has no split: every msde order
# goes to its own fixer (skills/msde/SKILL.md, fix loop), so no entry.
ROLE_BY_DOMAIN: dict[str, dict[str, str]] = {
    "ade": {"layout": "layout-fixer", "testbench": "bench-writer"},
    "vde": {"testbench": "tb-writer", "holdout_stimulus": "tb-writer",
            "formal": "property-writer"},
}


def role_prompt(skill: str | None, domain: str) -> str | None:
    if not skill:
        return None
    role = ROLE_BY_DOMAIN.get(skill, {}).get(domain, "fixer")
    return f"skills/{skill}/agents/{role}.md"

# Trigger-indexed knowledge: skills/<skill>/reference/remediations/<kind>.md,
# keyed by the FINDING type, never by topic. Skill directories don't exist
# yet at M1 (docs/design.md, "### M1."); resolved per-run from the
# workspace's own skill so this needs no change once they land.
REMEDIATION_GUIDANCE = (
    "Read the remediation reference(s) listed in `remediations` FIRST: what "
    "the finding means, known false-positive classes, the cheapest-first "
    "fix ladder, and the traps this project already hit. They are keyed to "
    "your cluster's kinds."
)


def remediation_dir(repo_root: Path, skill: str | None) -> Path | None:
    if not skill:
        return None
    d = repo_root / "skills" / skill / "reference" / "remediations"
    return d if d.is_dir() else None


def remediation_ref(kind: str, rem_dir: Path, checks=()) -> Path | None:
    """The one remediation file for `kind`: `<kind>.md`; else the nearest
    family, `<kind>` with trailing `_word`s dropped (sim_engine_error_
    singular_matrix -> sim_engine_error.md); else `<check>.md` when every
    finding shares one gate tool (klayout DRC rule names are an open set,
    so /ade keeps one analog_drc.md grouped by rule family)."""
    ref = rem_dir / f"{kind}.md"
    if ref.is_file():
        return ref
    parts = kind.split("_")
    for n in range(len(parts) - 1, 0, -1):
        ref = rem_dir / f"{'_'.join(parts[:n])}.md"
        if ref.is_file():
            return ref
    checks = {c for c in checks if c}
    if len(checks) == 1:
        ref = rem_dir / f"{checks.pop()}.md"
        if ref.is_file():
            return ref
    return None


def remediation_paths(kinds, rem_dir: Path | None = None,
                      checks=()) -> list[str]:
    """The remediation refs that exist for a cluster's kinds (sorted,
    unique). rem_dir is None until skill directories exist (M1) - always []."""
    if rem_dir is None:
        return []
    checks = list(checks)
    out = set()
    for kind in {k for k in (kinds or []) if k}:
        ref = remediation_ref(kind, rem_dir, checks)
        if ref is not None:
            out.add(str(ref).replace("\\", "/"))
    return sorted(out)


def load_input(path: Path) -> tuple[list[dict], dict]:
    """Accept a gate.py result (violations[], every severity, since M5 -
    failing[] before it, the fail_severities-only subset), a
    check_<gate>.py report (violations[]), or a cluster_violations payload
    (clusters[] - reclustered from their violations).

    `violations` is preferred over `failing` when a gate.py result carries
    both (M5, found running the fix loop for real on /vde's own `mutate`
    gate: most survivor_* findings are severity "info" - gates.yaml's
    fail_severities is [error] - so `failing` alone showed a fixer 1 of 12
    real survivors; the fuller `violations` list is what a fixer actually
    needs to raise a kill rate). An info-severity finding is NOT harmless
    to dispatch as its own cluster though (M5, found the hard way): the
    gate's own pass/fail comes from `failing_count` alone, never from an
    info finding, so an issue opened for one can never be closed by
    re-running the gate - `run()` below only ever opens an issue/order for
    a cluster at the gate's own failing severity (`criteria.
    fail_severities`, carried through as `meta["fail_severities"]` here),
    and folds same-gate info clusters into those orders as context
    instead."""
    data = checklib.load_json(path, "input report")
    meta = {"gate": data.get("gate"), "phase": data.get("phase"),
            "fail_severities": (data.get("criteria") or {}).get(
                "fail_severities")}
    if "violations" in data and isinstance(data["violations"], list):
        return data["violations"], meta
    if "failing" in data:
        return data["failing"], meta
    if "clusters" in data:
        vs = [v for c in data["clusters"] for v in c.get("violations", [])]
        return vs, meta
    raise CheckError(f"{path}: no failing/violations/clusters list found")


def review_fallback_from_source(clusters: list[dict], source: str) -> None:
    """Findings whose fixer fell back to 'review' but all share one gate
    `source` (a reviewer transcribed no domain): leave them in review - a
    human triages, same as /hwde's ERC fallback did for schematic-only
    findings with no kind. Kept as a hook for a future per-source default."""
    return


MERGE_MAX_SRC = 2   # clusters at/below this size are merge candidates
MERGE_CAP = 8        # max violations in one merged order


def merge_small_clusters(clusters: list[dict]) -> list[dict]:
    """Batch same-fixer clusters of <= MERGE_MAX_SRC violations into one
    cluster (capped at MERGE_CAP violations); larger clusters and lone
    candidates pass through untouched."""
    small: dict[str, list[dict]] = {}
    out: list[dict] = []
    for c in clusters:
        if c["count"] <= MERGE_MAX_SRC:
            small.setdefault(c["fixer"], []).append(c)
        else:
            out.append(c)
    for fixer, cands in small.items():
        if len(cands) == 1:
            out.append(cands[0])
            continue
        batch: list[dict] = []
        for c in cands + [None]:                    # None flushes the tail
            if c is not None and (not batch or
                    sum(b["count"] for b in batch) + c["count"] <= MERGE_CAP):
                batch.append(c)
                continue
            if len(batch) == 1:
                out.append(batch[0])
            elif batch:
                vs = [v for b in batch for v in b["violations"]]
                files = {b.get("file") for b in batch}
                sev = max((b["severity"] for b in batch),
                          key=lambda s: cluster_violations.SEV_RANK.get(s, 0))
                out.append({
                    "file": files.pop() if len(files) == 1 else None,
                    "module": None,
                    "kinds": sorted({k for b in batch for k in b["kinds"]}),
                    "checks": sorted({k for b in batch for k in b["checks"]}),
                    "severity": sev, "count": len(vs),
                    "fixer": fixer, "violations": vs,
                    "merged_from": len(batch),
                })
            batch = [c] if c is not None else []
    out.sort(key=lambda c: (-cluster_violations.SEV_RANK.get(c["severity"], 0),
                            -c["count"]))
    return out


def parallel_groups(orders: list[dict]) -> list[list[int]]:
    """Group order ids whose files don't overlap: orders inside one group
    are safe to run in parallel (docs/design.md 1.3: the clustering key is
    file/module/kind, so "regions don't overlap" becomes "files don't
    overlap"); groups run in sequence. An order with no file (e.g. a spec-
    level finding) is serialized (own group each)."""
    def files_of(o):
        vs = o["cluster"]["violations"]
        names = {v.get("file") for v in vs if v.get("file")}
        return names or None

    groups: list[dict] = []  # {"ids": [...], "files": [set, ...]}
    for o in orders:
        fs = files_of(o)
        if fs is None:
            groups.append({"ids": [o["id"]], "files": [None]})
            continue
        placed = False
        for g in groups:
            if all(f is not None and f.isdisjoint(fs) for f in g["files"]):
                g["ids"].append(o["id"])
                g["files"].append(fs)
                placed = True
                break
        if not placed:
            groups.append({"ids": [o["id"]], "files": [fs]})
    return [g["ids"] for g in groups]


# #104: a sizing order for a measure out of its bound carries
# sensitivity.py's ranking of the sizing parameters at that measure's
# failing corner, so the fixer turns the knob that moves it first.
SENSITIVITY_PAIRS = 2
SENSITIVITY_TOP = 3
SENSITIVITY_GUIDANCE = (
    "`sensitivity` ranks the sizing.yaml parameters by how hard each moves "
    "the failing measure at its corner (normalised = % change in the "
    "measure per % change in the parameter; to_bound = the linear step "
    "that reaches the bound, room = how far the parameter's own min/max "
    "lets it go). Start with the top parameter that has room, re-run the "
    "gate, and re-run engine/scripts/sensitivity.py if it moves less than "
    "predicted - the estimate is linear.")
BOUND_MSG_RE = re.compile(r"^(?:\[(\w+)\] )?(\S+) @ (\S+) = ")


def bound_fail_pairs(violations: list[dict]) -> list[tuple]:
    """The distinct (measure, corner, condition) of a cluster's
    sim_bound_fail findings, in order. The refs are [measure, corner]; a
    ua pad condition makes them a sorted set, so the message (simlib.
    compare_bounds' "name @ corner = ...", run_bench_at_corner's "[cond] "
    prefix) is what tells them apart."""
    out = []
    for v in violations:
        if v.get("kind") != "sim_bound_fail":
            continue
        m = BOUND_MSG_RE.match(v.get("msg") or "")
        if m:
            pair = (m.group(2), m.group(3), m.group(1) or v.get("condition"))
        elif len(v.get("refs") or []) == 2 and not v.get("condition"):
            pair = (v["refs"][0], v["refs"][1], None)
        else:
            continue
        if pair not in out:
            out.append(pair)
    return out


def sensitivity_for(workspace: Path, violations: list[dict]) -> list[dict]:
    """sensitivity.py's top parameters for the first SENSITIVITY_PAIRS
    failing (measure, corner)s. A run that cannot finish is an `error`
    entry on the order, never a failed dispatch: the order stands without
    it."""
    import sensitivity
    out = []
    for measure, corner, condition in bound_fail_pairs(
            violations)[:SENSITIVITY_PAIRS]:
        entry = {"measure": measure, "corner": corner}
        if condition:
            entry["condition"] = condition
        try:
            rep = sensitivity.analyse(workspace, measure, corner, condition,
                                      top=SENSITIVITY_TOP)
        except (CheckError, OSError, ValueError, KeyError) as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
        else:
            entry.update({
                "value": rep["value"], "bound": rep["bound"],
                "top": [p for p in rep["params"]
                        if p["normalised"] is not None][:SENSITIVITY_TOP],
                "unranked": [p["param"] for p in rep["params"]
                             if p["normalised"] is None],
                "report": rep["decks"]})
        out.append(entry)
    return out


# #386: a sizing order for an mc failure (yield_below_spec,
# sigma_above_spec) carries sensitivity.py --mismatch's ranking of the
# devices by their share of the measure's mismatch variance at that corner.
MISMATCH_TOP = 3
MISMATCH_GUIDANCE = (
    "`mismatch` ranks the devices by their share of the measure's random "
    "mismatch variance at the mc corner (sigma = the linear estimate of the "
    "mismatch-only MC sigma; sigma_if_area_doubled = that sigma with one "
    "device's W*L doubled, Pelgrom). Enlarge the top device's area first, "
    "keeping its W/L (and so the operating point), then re-run the mc gate.")
MC_REF_RE = re.compile(r"^([^@\s]+)@(\S+)$")


def mc_pairs(workspace: Path, violations: list[dict]) -> list[tuple]:
    """The distinct (measure, corner) of a cluster's mc findings, in order:
    a sigma_above_spec names its measure and `bench@corner`; a
    yield_below_spec names only `bench@corner`s, so every measure that
    bench's bounds.json declares stands for it."""
    out = []
    for v in violations:
        kind, refs = v.get("kind"), v.get("refs") or []
        if kind == "sigma_above_spec" and len(refs) == 2:
            m = MC_REF_RE.match(refs[1])
            found = [(refs[0], m.group(2))] if m else []
        elif kind == "yield_below_spec":
            found = []
            for ref in refs:
                m = MC_REF_RE.match(ref)
                if not m:
                    continue
                bounds = workspace / "tb" / (
                    Path(m.group(1)).stem + ".bounds.json")
                try:
                    decl = json.loads(bounds.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                for b in decl if isinstance(decl, list) else []:
                    if isinstance(b, dict) and isinstance(b.get("measure"),
                                                          str):
                        found.append((b["measure"].lower(), m.group(2)))
        else:
            continue
        for pair in found:
            if pair not in out:
                out.append(pair)
    return out


def mismatch_for(workspace: Path, violations: list[dict]) -> list[dict]:
    """sensitivity.py --mismatch's top devices for the first
    SENSITIVITY_PAIRS mc (measure, corner)s; a run that cannot finish is an
    `error` entry, never a failed dispatch."""
    import sensitivity
    out = []
    for measure, corner in mc_pairs(workspace, violations)[:SENSITIVITY_PAIRS]:
        entry = {"measure": measure, "corner": corner}
        try:
            rep = sensitivity.analyse_mismatch(workspace, measure, corner,
                                               top=MISMATCH_TOP)
        except (CheckError, OSError, ValueError, KeyError) as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
        else:
            entry.update({
                "value": rep["value"], "bound": rep["bound"],
                "sigma": rep["sigma"], "k_sigma": rep["k_sigma"],
                "top": [d for d in rep["devices"]
                        if d["variance"] is not None][:MISMATCH_TOP],
                "unranked": [u["device"] for u in rep["unranked"]],
                "global": rep["global"], "report": rep["decks"]})
        out.append(entry)
    return out


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--input", required=True,
                    help="gate result / check report / cluster payload JSON")
    ap.add_argument("--workspace", required=True,
                    help="the block workspace the fixers operate in")
    ap.add_argument("--out-dir",
                    help="work-order dir (default <workspace>/log/workorders)")
    ap.add_argument("--state", help="state.json - register orders as open "
                                    "issues (ids allocated there)")
    ap.add_argument("--out", help="write summary JSON here instead of stdout")
    ap.add_argument("--no-sensitivity", action="store_true",
                    help="skip sensitivity.py on sizing orders (#104)")
    args = ap.parse_args(argv)

    workspace = Path(args.workspace)
    if not workspace.is_dir():
        raise CheckError(f"workspace not found: {workspace}")

    violations, meta = load_input(Path(args.input))
    clusters = cluster_violations.cluster(violations)
    clusters = merge_small_clusters(clusters)

    # Only a cluster at the gate's OWN failing severity (gate.py's
    # `criteria.fail_severities`, default {"error"} exactly matching
    # gate.py's own evaluate() default) becomes an issue/work order: that is
    # the one thing a fixer re-running the gate can actually close. A
    # same-gate finding below that severity (a `mutate` survivor detail, a
    # `formal` bounded-not-proven depth, a `cover` line-not-covered) never
    # made the gate fail, so an issue opened for it alone could never close
    # by re-running the gate - it rides along as CONTEXT on the
    # failing-severity orders below instead (`info_context`), never as its
    # own issue.
    fail_sev = set(meta.get("fail_severities") or ["error"])
    failing_clusters = [c for c in clusters if c["severity"] in fail_sev]
    info_clusters = [c for c in clusters if c["severity"] not in fail_sev]
    info_context = [
        {k: c[k] for k in ("file", "module", "kinds", "checks", "severity",
                           "count", "violations")}
        for c in info_clusters]

    st = None
    skill = None
    state_path = Path(args.state) if args.state else (
        workspace / "state.json" if (workspace / "state.json").is_file()
        else None)

    # Hold the writer lock across load -> open_issue -> save, same as
    # jobs.py's start()/status() and gate.py's record_gate_result: a
    # dispatch can run while a `harden` job (jobs.py, detached, can run the
    # better part of an hour) is still writing this same workspace's
    # state.json, and State.save()'s compare-and-swap would otherwise raise
    # StaleWriteError on a perfectly good dispatch. No-op lock when there is
    # no state.json to guard.
    import contextlib
    import safelib
    lock_cm = (safelib.writer_lock(state_path, what="state.json")
              if state_path is not None else contextlib.nullcontext())
    with lock_cm:
        if state_path is not None:
            import state as state_mod
            st = state_mod.State.load(state_path)
            skill = st.data.get("skill")

        out_dir = Path(args.out_dir) if args.out_dir else workspace / "log" / "workorders"

        artifacts = {"workspace": str(workspace).replace("\\", "/")}
        for name in SIDECARS:
            f = workspace / name
            if f.exists():
                artifacts[Path(name).stem] = str(f).replace("\\", "/")

        rem_dir = None
        if state_path is not None:
            # repo root: two levels above engine/scripts (engine/ -> repo root)
            repo_root = ENGINE.parent
            rem_dir = remediation_dir(repo_root, skill)

        orders: list[dict] = []
        ts = time.strftime("%Y-%m-%dT%H:%M:%S")
        for c in failing_clusters:
            domain = DOMAINS.get(c["fixer"], DOMAINS["review"])
            if st is not None:
                rec = st.open_issue({
                    "gate": meta.get("gate"), "phase": meta.get("phase"),
                    "fixer": c["fixer"], "kinds": c.get("kinds"),
                    "severity": c.get("severity"), "count": c.get("count"),
                    "work_order": None,
                })
                oid = rec["id"]
            else:
                oid = len(orders) + 1
            remediations = remediation_paths(
                c.get("kinds"), rem_dir,
                {v.get("check") for v in c["violations"]})
            guidance = list(domain["guidance"])
            if remediations:
                guidance.insert(0, REMEDIATION_GUIDANCE)
            order = {
                "id": oid, "created": ts,
                "gate": meta.get("gate"), "phase": meta.get("phase"),
                "workspace": artifacts["workspace"], "fixer": c["fixer"],
                "role_prompt": role_prompt(skill, c["fixer"]),
                "allowed_scripts": domain["scripts"],
                "guidance": guidance,
                "remediations": remediations,
                "cluster": {k: c[k] for k in ("file", "module", "kinds",
                                              "checks", "severity", "count",
                                              "violations")},
                "info_context": info_context,
                "artifacts": artifacts,
                "scope": "fix ONLY the findings in `cluster`; `info_context` "
                         "(same gate, below its failing severity) is "
                         "background only, never its own fix target; do "
                         "not touch unrelated files; re-run the failed "
                         "gate when done",
            }
            if (c["fixer"] == "sizing" and not args.no_sensitivity
                    and (workspace / "sizing" / "sizing.yaml").is_file()):
                sens = sensitivity_for(workspace, c["violations"])
                if sens:
                    order["sensitivity"] = sens
                    order["guidance"].insert(0, SENSITIVITY_GUIDANCE)
            if c["fixer"] == "sizing" and not args.no_sensitivity:
                # a block with no sizing.yaml still has devices to rank
                mm = mismatch_for(workspace, c["violations"])
                if mm:
                    order["mismatch"] = mm
                    order["guidance"].insert(0, MISMATCH_GUIDANCE)
            out_dir.mkdir(parents=True, exist_ok=True)
            wo_path = out_dir / f"wo-{oid}.json"
            wo_path.write_text(json.dumps(order, indent=1), encoding="utf-8")
            if st is not None:
                for rec in st.data["open_issues"]:
                    if rec["id"] == oid:
                        rec["work_order"] = str(wo_path).replace("\\", "/")
            orders.append(order)

        if st is not None:
            st.save()

    by_domain: dict[str, int] = {}
    for o in orders:
        by_domain[o["fixer"]] = by_domain.get(o["fixer"], 0) + 1
    payload = {
        "script": SCRIPT,
        "status": "violations" if orders else "pass",
        "workspace": artifacts["workspace"], "gate": meta.get("gate"),
        "counts": {"orders": len(orders), "violations": len(violations),
                   "by_domain": by_domain,
                   "with_remediation": sum(1 for o in orders
                                           if o["remediations"]),
                   # below the gate's own fail_severities - never an issue
                   # on their own (see the comment above failing_clusters),
                   # attached as info_context on every order instead
                   "info_only_clusters": len(info_clusters),
                   "info_only_violations": sum(c["count"]
                                               for c in info_clusters)},
        "orders": [{"id": o["id"], "fixer": o["fixer"],
                    "role_prompt": o["role_prompt"],
                    "severity": o["cluster"]["severity"],
                    "file": o["cluster"]["file"], "kinds": o["cluster"]["kinds"],
                    "count": o["cluster"]["count"],
                    "remediations": o["remediations"],
                    "info_context_clusters": len(o["info_context"]),
                    "work_order": str(out_dir / f"wo-{o['id']}.json")
                    .replace("\\", "/")}
                   for o in orders],
        "parallel_groups": parallel_groups(orders),
        "out_dir": str(out_dir).replace("\\", "/"),
    }
    return payload, args.out


def main(argv=None) -> int:
    return checklib.cli_wrap(SCRIPT, lambda: run(argv), argv)


if __name__ == "__main__":
    raise SystemExit(main())
