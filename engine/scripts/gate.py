#!/usr/bin/env python
"""gate.py - evaluate a pipeline gate (docs/design.md 1.5).

    gate.py --gate <name> --workspace DIR [--skill vde|ade|msde]
            [--out FILE] [--commit MSG] [--no-record]
    gate.py --gate <name> --report <check-report.json> [--workspace DIR]
            [--no-record]
    gate.py --list [--skill vde]

A gate (defined in reference/gates.yaml, one table per skill) runs its
check_<tool>.py (M1: every tool is the stub, engine/scripts/check_stub.py -
docs/design.md, "### M1.") against the workspace and applies pass criteria:
it FAILS when the count of findings whose severity is in the gate's
fail_severities exceeds max_count. On pass, --commit MSG git-adds and
commits the block's own workspace directory, never the whole repo; it never
commits on failure and never pushes.

JSON to stdout (or --out): {script, gate, skill, status:pass|fail|
not_applicable, counts, criteria, failing:[findings that triggered],
inputs_at_start?, strength_at_start?, engine?, record_result, commit_result?}.
An error goes to --out as well, as {script, gate, status:error, error,
remediation}, so a caller reading --out never finds an earlier run there.
Exit 0 = pass or not applicable, 1 = fail, 2 = error (bad gate name,
missing tool, unreadable workspace, or a requested record/commit that did not
happen).

NOT APPLICABLE is its own answer, never a pass. A check that reports
`applicable: false` (check_mc.py on a spec with no `mc.enabled: true`) makes
the gate's status "not_applicable": it is not recorded in state.json (release
re-reads the spec for it every build, attest.not_applicable_reason) and
--commit commits nothing, because the caller's message titles a pass.

Ported from /hwde's scripts/gate.py (docs/design.md 1.3), generalized: hwde
dispatched per KiCad tool (erc/drc/verify/place/dfm/sim, each its own
Python function calling kc.py or a sibling script with bespoke args); every
chip-flow gate instead runs the SAME shape - `check_<tool>.py --workspace
<ws>` - dynamically imported and called as a sibling script's `run(argv)`,
so a new gate needs no change here, only a new check_<gate>.py and a
gates.yaml row. Waiver/durability handling (release-context strict gates)
is /hwde's U5 and is M3's job here (docs/design.md, "### M3.") - not ported
yet; `strict` and `--waivers` are reserved but unused at M1.

The gate RECORDS ITSELF. When the input sits inside a workspace (a
directory holding a state.json - found by walking the input's parents, or
named outright with --workspace), the result goes through
state.record_gate: input hashes, attempt count, stale-mark clearing all
apply. The input hashes are taken when the gate STARTS, before its check
reads anything (hash_inputs_at_start), and travel in the result as
`inputs_at_start`, with the gate's strength as `strength_at_start`;
`engine` names the engine code it ran on (statelib.engine_ran), with
--no-record too, since `state.py record-gate` can record that result later;
record_gate records those, not the files as they stand
when the run ends. An input edited while a long gate ran therefore leaves
the result stale (its recorded hash no longer matches), never fresh against
a file the check did not read, and the result's
record_result.inputs_changed_during_run names the kinds that moved. The one
exception is an input the gate rebuilds itself (invalidation.yaml
gate_rebuilds: the ade layout gates write <block>.gds and its abstract into
layout/ before they read it, #381): when only those outputs moved during
the run, that kind is recorded at its end-of-run hash, the GDS the check
read, and the result names it in `rebuilt_during_run`. A
--report run has no start to hash at, so its inputs are hashed at record
time as before. Pass AND fail are recorded (the fix loop wants every attempt). A
scratch/corpus input with no workspace records nothing, and the result says
so (`record_result.recorded: false` + reason); --no-record opts out
explicitly. An ERROR is never recorded as a result, but when the check
itself ends in error (refused, crashed, not built) the gate's earlier
recorded result gets a stale mark (mark_gate_error, edit_class
"gate_error"), so an older pass stops reading as fresh: a gate that did
not run is a refusal, never a pass. A toolchain chip-flow was not tested
with is refused before that (check_env.require_tested_tools), with the
workspace and its records untouched. --no-record skips that too. A --report
is judged and never recorded or committed (exit 2 without --no-record when
--workspace is given): it does not say which tool versions made it. A
REQUESTED-but-failed record is an operational error (exit 2),
exactly like a requested-but-failed commit: a caller keying on exit 0 must
not believe the evidence was preserved when it was not. With the record goes
the run's whole result, to reports/recorded/gate-<g>.json stamped with the
recorded ts (write_recorded_copy): state.json keeps only a few scalar facts,
and the design document (design_doc.py) reads the rest from that copy. It is
written before state.json is saved, so a copy that cannot be written leaves
the result unrecorded (exit 2), never recorded without its detail.
"""
from __future__ import annotations

import argparse
import copy
import importlib
import json
import subprocess
import sys
import traceback
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ENGINE = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))

import check_env  # noqa: E402
import checklib  # noqa: E402
import manifestlib  # noqa: E402
import safelib  # noqa: E402
import statelib  # noqa: E402

import yamlio  # noqa: E402

DEFAULT_GATES = ENGINE / "reference" / "gates.yaml"
MAX_REPORT_AGE_H = 24.0


# Parsed gates files, by their text: one release or freshness pass asks
# for the same gates.yaml hundreds of times, and parsing it in pure-Python
# YAML each time was the engine suite's largest single cost (9.4 s of
# 27.6 s in test_release_manifest.py). Keyed on the text, not size and
# mtime (a same-length rewrite within one mtime tick would hit a stale
# entry); callers get their own copy, so none can alter another's.
_GATES_CACHE: dict[str, dict] = {}


def load_gates(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    gates = _GATES_CACHE.get(text)
    if gates is None:
        data = yamlio.safe_load(text)
        gates = data.get("gates", {})
        if not gates:
            raise RuntimeError(f"no gates defined in {path}")
        _GATES_CACHE[text] = gates
    return copy.deepcopy(gates)


def skill_of(workspace: Path | None, explicit: str | None) -> str:
    if explicit:
        return explicit
    if workspace is not None and (Path(workspace) / "state.json").is_file():
        data = checklib.load_json(Path(workspace) / "state.json", "state.json")
        skill = data.get("skill")
        if skill:
            return skill
    raise RuntimeError(
        "cannot tell which skill this gate belongs to: give --workspace "
        "(a directory with a state.json carrying 'skill') or --skill "
        "explicitly")


def _reject_unless_completed(payload: dict, bad) -> None:
    """A check result counts only when it is 'pass' or 'violations' with a
    real violations list - 'skipped', None, a missing key, or anything else
    is a refusal, never silently recorded as a pass. `bad` is the caller's
    own raiser, so each call site keeps its own message prefix. Shared by
    run_report_for_gate (a check that just ran) and validate_report (a
    --report file), so the two can never drift apart on what "completed"
    means."""
    status = payload.get("status")
    if status not in ("pass", "violations"):
        bad(f"status {status!r} is not a completed run")
    if not isinstance(payload.get("violations"), list):
        bad("no 'violations' list - a missing key is invalid, not empty")


# What a harness that scores one gate on a scratch copy adds to its check's
# arguments (faults.py, bench.py), by the gate's tool. pex_sim refuses a layout
# with no fresh drc and lvs record, and a scratch copy has no records. main()
# never adds these: a recorded result is always the check's strict run.
HARNESS_ARGS = {"pex_sim": ["--no-signoff"]}


def run_report_for_gate(gate: dict, workspace: Path,
                        checks_dir: Path | None = None,
                        extra_args: list[str] | None = None) -> dict:
    """Import check_<tool>.py (sibling script, or --checks-dir for tests)
    and call its run(["--workspace", ...]) -> (payload, out), `extra_args`
    (HARNESS_ARGS, never from main) after the workspace. Every real
    check_<gate>.py follows this one shape; only the stub differs in that
    it always raises. The tools are held to the versions chip-flow was
    tested with first (check_env.require_tested_tools), here rather than in
    main() alone so that faults.py and bench.py are held to them too."""
    tool = gate.get("tool")
    if not tool:
        raise RuntimeError("gate has no 'tool'")
    search_dir = Path(checks_dir) if checks_dir else SCRIPTS
    mod_name = f"check_{tool}"
    script_path = search_dir / f"{mod_name}.py"
    if not script_path.is_file():
        raise RuntimeError(
            f"check script not found: {script_path} (gate tool {tool!r} - "
            "not built yet, or gates.yaml points at the wrong stem)")
    check_env.require_tested_tools()
    # Force a fresh import from search_dir every time, never a cached
    # sys.modules entry: tests reuse the same module name (check_stub,
    # check_fakegate) from different --checks-dir directories in one
    # process, and importlib.reload() alone would keep replaying whichever
    # directory's file was imported FIRST (reload uses the module's
    # original __spec__, not the current sys.path order).
    sys.modules.pop(mod_name, None)
    if str(search_dir) in sys.path:
        sys.path.remove(str(search_dir))
    sys.path.insert(0, str(search_dir))
    mod = importlib.import_module(mod_name)
    payload, _out = mod.run(["--workspace", str(workspace),
                             *(extra_args or [])])
    if payload.get("status") == "error":
        raise RuntimeError(f"{mod_name} report status is error: "
                           f"{payload.get('error')}")

    def bad(msg: str):
        raise RuntimeError(f"{mod_name} report refused: {msg}")

    _reject_unless_completed(payload, bad)
    return payload


def validate_report(gate_name: str, gate: dict, report: dict,
                    max_age_h: float = MAX_REPORT_AGE_H) -> None:
    """Refuse any --report that is not a fresh, successful, matching report
    for THIS gate. Every refusal raises -> exit 2, never a pass."""
    def bad(msg: str):
        raise RuntimeError(f"--report refused: {msg}")

    if not isinstance(report, dict):
        bad("not a JSON object")
    if report.get("report_schema") != checklib.REPORT_SCHEMA:
        bad(f"report_schema {report.get('report_schema')!r} (expected "
            f"{checklib.REPORT_SCHEMA}) - regenerate with the current tools")
    expected = f"check_{gate.get('tool')}"
    if report.get("script") != expected:
        bad(f"produced by {report.get('script')!r} but the {gate_name!r} "
            f"gate's tool expects {expected!r}")
    _reject_unless_completed(report, bad)

    from datetime import datetime, timezone
    gen = report.get("generated_at")
    try:
        gen_dt = datetime.fromisoformat(str(gen))
    except (TypeError, ValueError):
        gen_dt = None
    if gen_dt is None:
        bad(f"unparsable generated_at {gen!r}")
    if gen_dt.tzinfo is None:
        gen_dt = gen_dt.replace(tzinfo=timezone.utc)
    age_h = (datetime.now(timezone.utc) - gen_dt).total_seconds() / 3600.0
    if age_h < -5 / 60.0:
        bad(f"generated_at {gen} is in the future")
    if age_h > max_age_h:
        bad(f"report is {age_h:.1f} h old, staleness bound {max_age_h} h - "
            "re-run the tool")


# checklib's own report envelope keys (checklib.report/stamp): never a
# check-specific fact, so never duplicated into a gate result's own "facts".
_STANDARD_REPORT_KEYS = {
    "script", "status", "counts", "violations", "report_schema",
    "checker_version", "generated_at", "input", "input_digest",
}


def evaluate(gate_name: str, gate: dict, report: dict) -> dict:
    fail_sev = set(gate.get("fail_severities") or ["error"])
    max_count = int(gate.get("max_count", 0))
    violations = report.get("violations", [])
    failing = [v for v in violations if v.get("severity") in fail_sev]
    passed = len(failing) <= max_count
    # "An mc gate that doesn't apply ... should say not applicable, and must
    # never say pass" - `applicable: false` is checked BEFORE pass/fail, and
    # only an explicit False counts (a report without the key applies).
    if report.get("applicable") is False:
        status = "not_applicable"
    else:
        status = "pass" if passed else "fail"
    result = {
        "script": "gate",
        "gate": gate_name,
        "phase": gate.get("phase"),
        "tool": gate.get("tool"),
        "input_digest": report.get("input_digest"),
        "status": status,
        "criteria": {"fail_severities": sorted(fail_sev), "max_count": max_count},
        "counts": report.get("counts", {}),
        "failing_count": len(failing),
        "failing": failing,
        # The check's FULL violations list, every severity - not just the
        # fail_severities-matching subset above (M5, found running the fix
        # loop for real on /vde's own mutate gate: most survivor_* findings
        # are severity "info" by design, gates.yaml's fail_severities is
        # [error], so `failing` alone showed a fixer 1 of 12 real survivors
        # - the other 11 existed only in the check script's own raw report,
        # which nothing downstream of gate.py ever saw again). Pass/fail
        # and recording both still key off `failing`/`failing_count` alone,
        # unchanged; this is purely additional diagnostic fidelity for a
        # fixer or fix_dispatch.py to cluster against.
        "violations": violations,
    }
    # Whatever the check script reported beyond the standard envelope - a
    # kill rate and survivors by class (mutate), tests_run (sim/holdout), a
    # top module name (lint) - surfaces here rather than being silently
    # dropped: "gate.py --gate mutate ... reports a kill rate and survivors
    # by class" (docs/design.md "### M2.") needs this to actually be true of
    # the GATE's own output, not just the check script's.
    facts = {k: v for k, v in report.items() if k not in _STANDARD_REPORT_KEYS}
    if facts:
        result["facts"] = facts
    return result


find_workspace = statelib.find_workspace


RECORDED_DIR = Path("reports") / "recorded"


def report_text(body: dict, ws: str | None) -> str:
    """The gate's report as it is written: a workspace's reports are
    committed with its block, so they get the same scrub as state.json."""
    return json.dumps(checklib.record_safe(body, ws) if ws else body, indent=2)


def write_recorded_copy(ws: Path, gate_name: str, result: dict,
                        g: dict) -> None:
    """The recorded run's whole result, as reports/recorded/gate-<g>.json,
    stamped with the `ts` and `attempts` state.json records for it. state.json
    keeps only a few scalar facts per gate; design_doc.py reads the rest from
    here, and only while `recorded_ts` is still the gate's last recorded ts."""
    path = ws / RECORDED_DIR / f"gate-{gate_name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {**result, "recorded_ts": (g.get("last") or {}).get("ts"),
            "attempts": g.get("attempts")}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(checklib.record_safe(body, ws), indent=1),
                   encoding="utf-8")
    tmp.replace(path)


def record_gate_result(skill: str, gate_name: str, gate: dict, result: dict,
                       workspace: Path | None) -> dict:
    """Record the result in the workspace's state.json.

    Holds the state.json writer lock across load -> record_gate -> save, not
    just around save() itself: State.save() is a compare-and-swap that only
    takes the lock for the write, so two gates recording into the same
    workspace at once (two jobs.py jobs, or two `gate.py` invocations from
    parallel skill runs) could both load the same base bytes, both mutate,
    and have the second's save() raise StaleWriteError even though nothing
    else touched the file in between - a race, not a real conflict. state.py's
    own CLI (`record-gate` and every other mutator) already wraps its
    load/mutate/save in exactly this lock (state.py main(), "one OS-exclusive
    hold across load -> mutate -> save"); this mirrors it so gate.py's own
    self-recording path gets the same safety. safelib.writer_lock is
    re-entrant per-thread/per-process, so State.save()'s own internal
    `with writer_lock(...)` nests for free."""
    ws = find_workspace(None, str(workspace) if workspace else None)
    if ws is None:
        return {"ok": True, "recorded": False,
                "reason": "no state.json above the workspace - nothing to "
                          "record (corpus/scratch input)"}
    imap = statelib.load_map()
    if gate_name not in (imap["gate_inputs"].get(skill) or {}):
        return {"ok": True, "recorded": False,
                "workspace": str(ws).replace("\\", "/"),
                "reason": f"gate {gate_name!r} has no gate_inputs entry for "
                          f"skill {skill!r} in invalidation.yaml - a result "
                          "with no input hashes is not evidence, so it is "
                          "not recorded"}
    state_path = ws / "state.json"
    try:
        import state as state_mod  # sibling script
        with safelib.writer_lock(state_path, what="state.json"):
            st = state_mod.State.load(state_path)
            g = st.record_gate(gate_name, result, gate.get("phase"))
            write_recorded_copy(ws, gate_name, result, g)
            st.save()
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        return {"ok": False, "recorded": False,
                "workspace": str(ws).replace("\\", "/"),
                "reason": f"{type(exc).__name__}: {exc}"}
    out = {"ok": True, "recorded": True,
           "workspace": str(ws).replace("\\", "/"), "gate": gate_name,
           "status": g["status"], "attempts": g["attempts"],
           "inputs": (g.get("last") or {}).get("inputs")}
    moved = (g.get("last") or {}).get("inputs_changed_during_run")
    if moved:
        out["inputs_changed_during_run"] = moved
    return out


def hash_inputs_at_start(skill: str, gate_name: str,
                         workspace: Path | None) -> dict | None:
    """{kind: hash} for every input `gate_name` reads, taken before its
    check runs, so the result is recorded against the files the check read
    (state.record_gate, result["inputs_at_start"]). None when nothing would
    be recorded anyway: no state.json at the workspace, or a gate with no
    gate_inputs entry (record_gate_result says why)."""
    try:
        ws = find_workspace(None, str(workspace) if workspace else None)
    except RuntimeError:
        return None     # record_gate_result reports the missing state.json
    if ws is None:
        return None
    imap = statelib.load_map()
    if gate_name not in (imap["gate_inputs"].get(skill) or {}):
        return None
    registry = checklib.load_json(ws / "state.json",
                                  "state.json").get("artifacts") or {}
    return statelib.gate_input_hashes(ws, skill, gate_name, imap, registry)


def rebuild_snapshot_at_start(skill: str, gate_name: str,
                              workspace: Path | None) -> dict | None:
    """statelib.rebuild_snapshot of the inputs `gate_name` rebuilds itself
    (invalidation.yaml gate_rebuilds), taken next to hash_inputs_at_start;
    None when nothing would be recorded or the gate rebuilds nothing."""
    try:
        ws = find_workspace(None, str(workspace) if workspace else None)
    except RuntimeError:
        return None
    if ws is None:
        return None
    imap = statelib.load_map()
    registry = checklib.load_json(ws / "state.json",
                                  "state.json").get("artifacts") or {}
    snap = statelib.rebuild_snapshot(ws, skill, gate_name, imap, registry)
    return snap or None


def settle_rebuilt_inputs(skill: str, gate_name: str, workspace: Path,
                          inputs_at_start: dict, snap: dict) -> list[str]:
    """For each input the gate rebuilt itself (#381): when the only files
    that moved during the run are its own outputs (the GDS and abstract
    layout_gen.build() wrote), move inputs_at_start[kind] to the hash as the
    run left it - the GDS the check read - and return those kinds. A kind
    where anything else moved keeps its start hash, so it reads stale."""
    ws = find_workspace(None, str(workspace))
    imap = statelib.load_map()
    registry = checklib.load_json(ws / "state.json",
                                  "state.json").get("artifacts") or {}
    after = statelib.rebuild_snapshot(ws, skill, gate_name, imap, registry)
    settled = []
    for kind, before in snap.items():
        if kind not in inputs_at_start or before == after.get(kind, {}):
            continue
        if statelib.only_rebuilt_outputs_moved(before, after.get(kind, {})):
            inputs_at_start[kind] = statelib.hash_kind(ws, kind, imap,
                                                       registry)[1]
            settled.append(kind)
    return settled


def mark_gate_error(gate_name: str, error: str,
                    workspace: Path | None) -> dict:
    """The check for `gate_name` ended in error: stale-mark the gate's
    earlier recorded result (state.State.mark_gate_error) so a pass from
    before no longer reads as fresh. Same writer lock as
    record_gate_result. Never raises - the run is already exit 2, and the
    outcome goes into the error JSON as `stale_mark`."""
    try:
        ws = find_workspace(None, str(workspace) if workspace else None)
    except RuntimeError:
        ws = None       # --workspace with no state.json: nothing recorded
    if ws is None:
        return {"ok": True, "marked": False,
                "reason": "no state.json at the workspace"}
    state_path = ws / "state.json"
    try:
        import state as state_mod  # sibling script
        with safelib.writer_lock(state_path, what="state.json"):
            st = state_mod.State.load(state_path)
            mark = st.mark_gate_error(gate_name, error)
            if mark is None:
                return {"ok": True, "marked": False,
                        "reason": "no earlier recorded result to distrust"}
            st.save()
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        return {"ok": False, "marked": False,
                "reason": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "marked": True, "ts": mark["ts"]}


def repo_root(start: Path) -> Path | None:
    proc = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                          cwd=str(start), capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        return None
    return Path(proc.stdout.strip())


def git_commit_on_pass(msg: str, workspace: Path) -> dict:
    """Stage the block's own workspace and commit (only called on gate
    pass). Never `git add -A`: a parallel session's dirty files never ride
    along in a gate commit. Never pushes."""
    root = repo_root(workspace)
    if root is None:
        return {"committed": False, "ok": False,
                "reason": f"{workspace} is not inside a git repo"}

    def git(*args):
        return subprocess.run(["git", *args], cwd=str(root),
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")

    try:
        ws_rel = workspace.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return {"committed": False, "ok": False,
                "reason": f"workspace {workspace} is outside the repo {root}"}

    def in_scope(p: str) -> bool:
        return p == ws_rel or p.startswith(ws_rel + "/")

    status = git("status", "--porcelain", "-uall")
    if status.returncode != 0:
        return {"committed": False, "ok": False,
                "reason": f"git status failed: {status.stderr.strip()}"}
    if not status.stdout.strip():
        return {"committed": False, "ok": True, "reason": "nothing to commit"}
    dirty = [ln[3:].strip().strip('"').replace("\\", "/")
             for ln in status.stdout.splitlines() if ln.strip()]

    staged = git("diff", "--cached", "--name-only")
    if staged.returncode != 0:
        return {"committed": False, "ok": False,
                "reason": f"git diff --cached failed: {staged.stderr.strip()}"}
    pre_outside = [p.strip().strip('"').replace("\\", "/")
                   for p in staged.stdout.splitlines() if p.strip()]
    pre_outside = [p for p in pre_outside if not in_scope(p)]
    if pre_outside:
        return {"committed": False, "ok": False, "scope": ws_rel,
                "reason": "pre-staged paths outside the workspace (a commit "
                          "would sweep them): "
                          + ", ".join(sorted(pre_outside)[:20])}

    inside = [d for d in dirty if in_scope(d)]
    outside = [d for d in dirty if d not in inside]
    extras: dict = {"scope": ws_rel}
    if outside:
        extras["excluded_dirty"] = outside
    if not inside:
        return {"committed": False, "ok": True,
                "reason": "nothing to commit inside the workspace", **extras}
    add = git("add", "--", ws_rel)
    if add.returncode != 0:
        return {"committed": False, "ok": False,
                "reason": f"git add failed: {add.stderr.strip()}", **extras}
    commit = git("commit", "-m", msg)
    if commit.returncode != 0:
        return {"committed": False, "ok": False,
                "reason": f"git commit failed: {commit.stderr.strip()}",
                **extras}
    rev = git("rev-parse", "--short", "HEAD")
    return {"committed": True, "ok": True, "commit": rev.stdout.strip(),
            **extras}


def main(argv: list[str] | None = None) -> int:
    checklib.utf8_stdout()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--gate", help="gate name from gates.yaml")
    ap.add_argument("--gates", default=str(DEFAULT_GATES),
                    help="path to gates.yaml")
    ap.add_argument("--skill", choices=statelib.SKILLS,
                    help="skill the gate belongs to (default: read from "
                         "--workspace's state.json)")
    ap.add_argument("--workspace", help="block workspace (state.json inside)")
    ap.add_argument("--checks-dir", help="directory holding check_<tool>.py "
                    "(default: engine/scripts, alongside gate.py; tests "
                    "point this elsewhere)")
    ap.add_argument("--report", help="evaluate this report JSON instead of "
                                     "running the tool")
    ap.add_argument("--max-report-age-h", type=float, default=MAX_REPORT_AGE_H)
    ap.add_argument("--out", help="write gate result JSON here instead of stdout")
    ap.add_argument("--commit", metavar="MSG",
                    help="git commit the workspace on gate pass with this message")
    ap.add_argument("--no-record", action="store_true", dest="no_record",
                    help="evaluate only - do not record the result in "
                         "state.json")
    ap.add_argument("--list", action="store_true", help="list gates and exit")
    args = ap.parse_args(argv)

    error_mark = None
    inputs_at_start = None
    strength_at_start = None
    engine = None
    rebuild_snap = None
    try:
        gates = load_gates(Path(args.gates))
        if args.list:
            listing = {skill: {name: {"phase": g.get("phase"),
                                      "tool": g.get("tool")}
                               for name, g in rows.items()}
                      for skill, rows in gates.items()
                      if not args.skill or skill == args.skill}
            print(json.dumps({"script": "gate", "gates": listing}, indent=2))
            return 0
        if not args.gate:
            ap.error("--gate is required (or use --list)")

        skill = skill_of(Path(args.workspace) if args.workspace else None,
                         args.skill)
        rows = gates.get(skill) or {}
        if args.gate not in rows:
            raise RuntimeError(
                f"unknown gate {args.gate!r} for skill {skill!r}; known: "
                f"{', '.join(rows)}")
        gate = rows[args.gate]

        if args.report:
            if args.commit or (args.workspace and not args.no_record):
                raise RuntimeError(
                    "a --report is judged, never recorded or committed: it "
                    "does not say which tool versions made it. Run the gate "
                    "without --report to record it, or add --no-record (and "
                    "drop --commit) to only judge the report")
            report = json.loads(Path(args.report).read_text(encoding="utf-8"))
            validate_report(args.gate, gate, report,
                            max_age_h=args.max_report_age_h)
        else:
            if not args.workspace:
                ap.error("--workspace is required unless --report is given")
            # Before anything in the workspace is touched: a gate refused for
            # its toolchain read nothing, so an earlier pass stays as it was.
            check_env.require_tested_tools()
            engine = statelib.engine_id()
            # The brief: "hash the inputs when the gate starts and record
            # those" - taken here, before the check reads a file.
            if not args.no_record:
                inputs_at_start = hash_inputs_at_start(
                    skill, args.gate, Path(args.workspace))
                rebuild_snap = rebuild_snapshot_at_start(
                    skill, args.gate, Path(args.workspace))
                strength_at_start = statelib.gate_strength(skill, args.gate)
                statelib.drop_harden_records(Path(args.workspace).resolve(), skill,
                                             args.gate, statelib.load_map())
                statelib.drop_view_records(Path(args.workspace).resolve(), skill,
                                           args.gate, statelib.load_map())
            try:
                report = run_report_for_gate(
                    gate, Path(args.workspace).resolve(),
                    Path(args.checks_dir) if args.checks_dir else None)
            except Exception as exc:  # noqa: BLE001 - re-raised below
                if not args.no_record:
                    error_mark = mark_gate_error(
                        args.gate, f"{type(exc).__name__}: {exc}",
                        Path(args.workspace))
                raise
            engine = statelib.engine_ran(engine, statelib.engine_id())

        result = evaluate(args.gate, gate, report)
        if (not args.report and args.gate
                in manifestlib.SIGNOFF_TOOL_GATES.get(skill, ())):
            # #517: the layout tools this run used, so release can tell
            # a toolchain upgrade since signoff
            result["tools"] = manifestlib.gate_tools()
        if (result["status"] == "pass" and args.workspace
                and not args.report and not args.no_record):
            statelib.write_harden_records(Path(args.workspace).resolve(), skill,
                                          args.gate, statelib.load_map())
            statelib.write_view_records(Path(args.workspace).resolve(), skill,
                                        args.gate, statelib.load_map())
        if args.workspace:
            # what the gate writes and records names the workspace's files
            # relative to it, and holds nothing State.save would scrub
            result = checklib.record_safe(result, args.workspace)
        if inputs_at_start is not None:
            if rebuild_snap:
                rebuilt = settle_rebuilt_inputs(skill, args.gate,
                                                Path(args.workspace),
                                                inputs_at_start, rebuild_snap)
                if rebuilt:
                    result["rebuilt_during_run"] = rebuilt
            result["inputs_at_start"] = inputs_at_start
        if strength_at_start is not None:
            result["strength_at_start"] = strength_at_start
        if engine is not None:
            result["engine"] = engine

        if result["status"] == "not_applicable":
            # Never recorded: a result keyed on this gate's inputs would stay
            # fresh after the spec turned the gate on (check_mc.py's own
            # comment); release asks the spec again instead.
            if not args.no_record:
                result["record_result"] = {
                    "ok": True, "recorded": False,
                    "reason": "not applicable is never recorded - release "
                              "re-reads spec.yaml for it"}
            if args.commit:
                result["commit_result"] = {
                    "committed": False, "ok": True,
                    "reason": "gate not applicable - nothing committed under "
                              "a pass message"}
        elif not args.no_record:
            result["record_result"] = record_gate_result(
                skill, args.gate, gate, result,
                Path(args.workspace) if args.workspace else None)
            if args.workspace:
                result["record_result"] = checklib.record_safe(
                    result["record_result"], args.workspace)

        if result["status"] == "pass" and args.commit:
            if not args.workspace:
                raise RuntimeError("--commit requires --workspace")
            # Write the report first so the commit carries this run's
            # report, not the last one's, and leaves no modified copy.
            if args.out:
                Path(args.out).parent.mkdir(parents=True, exist_ok=True)
                Path(args.out).write_text(report_text(result, args.workspace),
                                          encoding="utf-8")
            result["commit_result"] = git_commit_on_pass(
                args.commit, Path(args.workspace))
    except Exception as exc:  # noqa: BLE001 - the exit-2 contract
        # The error goes where the result would have: a caller reading
        # --out must not find the last run's pass there instead.
        body = {"script": "gate", "gate": args.gate, "status": "error",
                "error": traceback.format_exc(),
                "remediation": f"{type(exc).__name__}: {exc}"}
        if error_mark is not None:
            body["stale_mark"] = error_mark
        text = report_text(body, args.workspace)
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(text, encoding="utf-8")
            print(f"gate {args.gate}: ERROR ({exc}) - see {args.out}",
                  file=sys.stderr)
        else:
            print(text)
        return 2

    text = report_text(result, args.workspace)
    cr = result.get("commit_result")
    if args.out and cr is not None and cr.get("committed"):
        # Already written and committed above; rewriting it to add the
        # commit id would leave the tree dirty again.
        print(f"gate {args.gate}: committed {cr.get('commit')}",
              file=sys.stderr)
    elif args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        print(text)

    n = result.get("failing_count", 0)
    if result["status"] == "not_applicable":
        print(f"gate {args.gate}: NOT APPLICABLE - "
              f"{(result.get('facts') or {}).get('reason') or 'the check says it does not apply'}",
              file=sys.stderr)
        return 0
    print(f"gate {args.gate}: {result['status'].upper()} "
          f"({n} failing / {result['counts'].get('total', 0)} total)",
          file=sys.stderr)
    rr = result.get("record_result")
    if rr is not None and rr.get("inputs_changed_during_run"):
        print(f"gate {args.gate}: recorded STALE - "
              f"{', '.join(rr['inputs_changed_during_run'])} changed while "
              "the gate ran; re-run it against the current files",
              file=sys.stderr)
    if rr is not None and not rr.get("ok"):
        print(f"gate {args.gate}: result NOT recorded in state.json - "
              f"{rr.get('reason')}", file=sys.stderr)
        return 2
    if cr is not None and not cr.get("ok"):
        print(f"gate {args.gate}: requested commit did not occur - "
              f"{cr.get('reason')}", file=sys.stderr)
        return 2
    return 0 if result["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
