#!/usr/bin/env python
"""check_release.py - the release gate (docs/design.md 1.5, "### M3.").

    check_release.py --workspace DIR [--out FILE]

gates.yaml's `release` row names its tool "attest, strict" (docs/design.md
1.5's table) - this script is the check_<tool>.py wrapper gate.py's generic
dispatch (run_report_for_gate: import check_<tool>, call run(argv), expect
checklib's report shape) needs in order to run it exactly like every other
gate. The actual strict-release-coverage logic - walk every gate gates.yaml
registers for the skill, refuse unless each has a fresh recorded pass or a
durable waiver - already lives in attest.py's own build(); this script calls
it directly and reshapes its "problems" (plain strings) into checklib
violations so gate.py's evaluate() can apply gates.yaml's fail_severities/
max_count the same way it does for every other gate's findings.

"A gate that did not run is a refusal, never a pass" applies one level up
here too: attest.py's build() itself already refuses (returns problems, not
an attestation) for ANY gate with no recorded result, a stale one, or a
recorded FAIL - there is no path through this script that reports "pass"
without attest.py's own build() having produced a real attestation body.

On success, writes reports/checks.json (attest.py's write_attestation) -
docs/design.md section 2's "The record of what ran is the release."

A vde block's `check: measure` requirements (issue #89) are checked here:
each bound names the recorded gate fact it is held to (measurelib.py), and
release fails `measure_out_of_bounds` for a value outside its limits and
`measure_missing` for one no recorded run holds. A bound on the enclosing
msde block's record is deferred to that block's release, which runs after
cosim and checks it here too. facts.measures lists every bound as
pass/fail/missing/deferred; `eda python engine/scripts/measures.py
--workspace DIR` prints the same table any time before release.

An msde block (M10) owes one thing more: "both nested runs released, top
gates fresh" (docs/design.md 1.5's msde release row). Its two sides are
nested workspaces at `digital/` (skill vde) and `analog/` (skill ade), each
with its own state.json (docs/design.md 5); release refuses unless each
exists, carries the right skill, and its own reports/checks.json still
verifies against its current files and state (attest.py verify) - so a
nested RTL or netlist edit after that side released reads as a stale
nested release and refuses here, whatever the top gates say.

A hardened tile (vde or msde) also gets release/manifest.json, in the workspace
and in the staged tree: each deliverable's sha256 and the gate records holding
it (manifestlib.py, issue #132). A file in the tree no gate holds refuses as
`deliverable_untied`. A refused release writes the manifest too, marked
`released: false`; checks.json's tt_submission holds the digest of a released
one. `chip-flow release --verify DIR` checks a submission tree against it.

A tile's harden outputs must still be the ones its harden recorded in
harden/outputs.json when it passed (#164): a LEF, SDF or SPEF swapped after
the harden refuses as `harden_output_changed`, naming the kind. The LEF is
also an input of precheck and the LEF, SDF and SPEF of release, so the swap
reads stale in the state too.

Every file git tracks under the workspace, nested sides included, is read for
a user-home path or a private machine name (checklib.private_lines, #509):
record_safe cleans only what gate.py and state.py write, so text written by
other code or by hand would ship. Each hit refuses as
`committed_private_value` with its file and line, the value shown as `~` or
`<host>`. Binary files are skipped.

A tile's recorded harden must also hold a whole QoR record (#556): one with
no qor block (recorded before #65), or missing its metrics, a tool or PDK
version or its config hash, refuses as `qor_record_missing`.

A release that would pass is also verified on a clean copy of the block
(#513): the files git would commit under the workspace (tracked, plus
untracked ones .gitignore does not hide) are copied out with the new
checks.json and `attest.py verify` runs there, nested sides included. A
gate record that holds only because of an ignored file (harden runs/, a
log/) refuses as `clean_checkout_stale`, naming the gates and the ignored
paths their inputs hash, instead of reading stale in the next clone. A
workspace git would not commit (outside a work tree, or ignored whole) is
recorded as not checked, never as passed.

A tile also needs a fresh precheck drift verdict (#512): its
reports/precheck_drift.json (precheck_drift.py --out) must pass, be for
the tt-support-tools commit VENDORED.md pins now, and be at most
--max-drift-age-d days old. A missing, failing, other-pin or stale one
refuses as `precheck_drift_unrecorded`; a passing one is written into the
manifest's versions and the tt_submission record.

Each layout gate (klayout, magic, netgen; an msde tile's sides' too)
records the versions it ran on (#517). A record with none, or with one
the release toolchain no longer has, refuses as `signoff_tools_mismatch`
naming the gate, the tool and both versions; the recorded versions go
into the manifest's versions and the tt_submission as `signoff_tools`.

Each gate's record also names the engine code it ran on (#434): a commit, a
digest of engine/ and bin/, and the files edited but not committed. A record
with such edits refuses as `engine_uncommitted`: nobody else can run that
code. Records from different engine code, or a release cut on other code
than they ran on, are named in the `engine_mixed` warning, and records that
name none in `engine_unrecorded`. Those two don't refuse, for docs/design.md
1.6's reason: the engine changes often, and a change that can turn a pass
into a fail bumps the gate's `strength`, which does.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ENGINE = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))
import checklib  # noqa: E402
import attest as attest_mod  # noqa: E402
import manifestlib  # noqa: E402
import measurelib  # noqa: E402
import precheck_drift  # noqa: E402
import qorlib  # noqa: E402
import speclib  # noqa: E402
import statelib  # noqa: E402
import ttlib  # noqa: E402
import ttship  # noqa: E402

SCRIPT = "check_release"


def input_path(ws: Path) -> Path:
    """The path this release's report digests: the first input kind
    invalidation.yaml's gate_inputs names for this skill's release (rtl
    for vde, netlist for ade, interface for msde)."""
    data = checklib.load_json(ws / "state.json", "state.json")
    imap = statelib.load_map()
    kinds = (imap["gate_inputs"].get(data.get("skill")) or {}).get("release")
    if not kinds:
        raise checklib.CheckError(
            f"invalidation.yaml has no gate_inputs.{data.get('skill')}."
            "release - a release with no input hashes is not evidence")
    return ws / statelib.kind_path(kinds[0], imap, data.get("artifacts"))


def with_tt_submission(att: dict, record: dict) -> dict:
    """The attestation with the TT submission record (signoff versions and
    what the workflow ships) inside it, its digest recomputed over the
    whole body exactly as attest.build/verify compute it."""
    body = {k: v for k, v in att.items() if k != "attestation_sha256"}
    body["tt_submission"] = record
    body["attestation_sha256"] = hashlib.sha256(
        json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
    return body


def pad_reset_warnings(ws: Path, skill: str | None) -> list[dict]:
    """A PAD_RESET_SYNC_OFF warning for the tile's spec (vde: its own,
    msde: its digital side's) when it opts out of the rst_n synchroniser."""
    spec_path = ws / ("digital/spec/spec.yaml" if skill == "msde"
                      else "spec/spec.yaml")
    if not spec_path.is_file():
        return []
    spec = speclib.load_spec(spec_path)
    try:
        reason = ttlib.pad_reset_opt_out(spec)
    except ttlib.TTError as exc:
        raise checklib.CheckError(str(exc)) from exc
    if reason is None:
        return []
    return [{"kind": ttlib.PAD_RESET_SYNC_OFF,
             "file": str(spec_path.relative_to(ws)),
             "msg": "rst_n reaches the block without the pad reset "
                    f"synchroniser (pad_reset_sync off): {reason}"}]


def tracked_files(ws: Path) -> list[str] | None:
    """The files git tracks under ws (nested sides included), relative to
    ws; None when ws is not in a git work tree."""
    try:
        out = subprocess.run(
            ["git", "-C", str(ws), "ls-files", "-z", "--", "."],
            capture_output=True, check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return [p for p in out.decode("utf-8", "replace").split("\0") if p]


def committed_private(ws: Path) -> tuple[list[dict], dict]:
    """#509: a user-home path or a private machine name in any file the
    block commits, whatever wrote it: record_safe cleans only the records
    gate.py and state.py write. Binary files are skipped."""
    files = tracked_files(ws)
    if files is None:
        return [], {"tracked_files": None,
                    "why": "not in a git work tree: nothing is committed"}
    found = []
    for rel in files:
        path = ws / rel
        try:
            data = path.read_bytes()
        except OSError:
            continue    # tracked but deleted in the work tree
        if b"\0" in data[:8192]:
            continue
        text = data.decode("utf-8", "replace")
        for line, masked in checklib.private_lines(text):
            found.append(checklib.violation(
                "release", "error", rel, None, "committed_private_value", [],
                f"{rel}:{line} commits a home path or machine name: "
                f"{masked[:160]} - replace it with a workspace-relative path, "
                "`~` or `<host>` and commit the fix", "check_release",
                line=line))
    return found, {"tracked_files": len(files)}


def commit_files(ws: Path) -> tuple[list[str], str] | None:
    """The files a commit of ws would carry (tracked, plus untracked ones
    .gitignore does not hide), relative to ws, and ws's path from the
    repo root; None when ws is not in a git work tree."""
    try:
        out = subprocess.run(
            ["git", "-C", str(ws), "ls-files", "-z", "--cached", "--others",
             "--exclude-standard", "--", "."],
            capture_output=True, check=True, timeout=60).stdout
        prefix = subprocess.run(
            ["git", "-C", str(ws), "rev-parse", "--show-prefix"],
            capture_output=True, check=True, timeout=60,
            text=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    files = sorted({p for p in out.decode("utf-8", "replace").split("\0")
                    if p})
    return files, prefix


def empty_dirs(ws: Path) -> list[str]:
    """ws's empty directories, relative to it. Git carries none, but a
    workspace's skeleton dirs (formal/, tb/) are made empty by
    `state.py init`, and a gate may hash one: that is no ignored file, so
    the clean copy keeps them."""
    out = []
    for root, dirs, files in os.walk(ws):
        dirs[:] = [d for d in dirs if d != ".git"]
        if not dirs and not files and Path(root) != ws:
            out.append(str(Path(root).relative_to(ws)))
    return out


def not_copied(ws: Path, copy: Path, rel: str) -> list[str]:
    """The topmost paths at or under `rel` that are in ws but not in its
    clean copy: what an input of that path hashes that git would not
    carry (a runs/ dir is named once, not file by file)."""
    src = ws / rel
    if not src.exists():
        return []
    if not src.is_dir() or src.is_symlink():
        return [] if (copy / rel).exists() else [rel]
    out = []
    for child in sorted(src.iterdir()):
        sub = f"{rel}/{child.name}"
        if not (copy / sub).exists():
            out.append(sub)
        elif child.is_dir() and not child.is_symlink():
            out += not_copied(ws, copy, sub)
    return out


def _gone_gates(ws: Path, copy: Path, imap: dict) -> list[tuple[str, str]]:
    """(gate, ignored path) for each gate fresh in ws but not in its clean
    copy, with each input path the copy lacks; the path is "" when the
    gate goes stale only through a gate before it."""
    data = checklib.load_json(ws / "state.json", "state.json")
    here = statelib.freshness_report(data, ws, imap)["gates"]
    there = statelib.freshness_report(
        checklib.load_json(copy / "state.json", "state.json"), copy,
        imap)["gates"]
    registry = data.get("artifacts") or {}
    out = []
    for gate, v in there.items():
        if v.get("fresh") or not here.get(gate, {}).get("fresh"):
            continue
        paths = sorted({statelib.kind_path(k, imap, registry)
                        for k in v.get("changed_inputs") or []
                        if k in imap["artifact_kinds"]})
        paths = [m for p in paths if not statelib.is_pdk_path(p)
                 for m in not_copied(ws, copy, p)]
        out += [(gate, p) for p in paths] or [(gate, "")]
    return out


def clean_checkout(ws: Path, att: dict) -> tuple[list[dict], dict]:
    """#513: verify the release on a copy of what git would commit, so a
    record that holds only because of an ignored file refuses here, not
    in the next clone."""
    found = commit_files(ws)
    if found is None:
        return [], {"checked": False,
                    "why": "not in a git work tree: nothing is committed"}
    files, prefix = found
    if "state.json" not in files:
        return [], {"checked": False, "why": "git would not commit this "
                    "workspace's state.json (ignored or outside the repo)"}
    imap = statelib.load_map()
    with tempfile.TemporaryDirectory(prefix="release-clean-") as tmp:
        copy = Path(tmp) / prefix if prefix else Path(tmp) / "ws"
        for rel in files:
            src = ws / rel
            if not (src.is_file() or src.is_symlink()):
                continue    # tracked but deleted in the work tree
            (copy / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, copy / rel, follow_symlinks=False)
        for empty in empty_dirs(ws):
            (copy / empty).mkdir(parents=True, exist_ok=True)
        attest_mod.write_attestation(copy, att)
        verdict = attest_mod.verify(copy)
        if verdict.get("valid"):
            return [], {"checked": True, "files": len(files)}
        gone = _gone_gates(ws, copy, imap)
        for side in attest_mod.NESTED:
            if (ws / side / "state.json").is_file() \
                    and (copy / side / "state.json").is_file():
                gone += [(f"{side}/{g}", f"{side}/{p}" if p else "")
                         for g, p in _gone_gates(ws / side, copy / side,
                                                 imap)]
    gates = sorted({g for g, _ in gone})
    paths = sorted({p for _, p in gone if p})
    msg = ("a clean checkout of what git would commit does not verify: "
           + str(verdict.get("reason"))[:400]
           + (f"; stale there: {', '.join(gates)}" if gates else "")
           + (f"; their inputs hash ignored paths: {', '.join(paths)}"
              if paths else "")
           + " - commit what the records hash (or the gate's view record), "
           "or re-run the gate from committed inputs")
    return [checklib.violation(
        "release", "error", None, None, "clean_checkout_stale", [], msg,
        "check_release")], {"checked": True, "files": len(files),
                            "stale_gates": gates, "ignored_paths": paths}


def qor_record_problems(ws: Path, harden_gate: str) -> list[str]:
    """#556: the tile's recorded harden must hold a whole QoR record
    (metrics, tool and PDK versions, config hash). One recorded before
    #65, or with a gap, ships a GDS nobody can compare or replay."""
    rel = f"reports/recorded/gate-{harden_gate}.json"
    try:
        rec = json.loads((ws / rel).read_text(encoding="utf-8"))
    except FileNotFoundError:
        gaps = ["qor"]
        why = "is missing"
    except (OSError, ValueError):
        gaps = ["qor"]
        why = "is not readable JSON"
    else:
        gaps = qorlib.record_gaps(qorlib.record_of(rec))
        why = "lacks " + ", ".join(gaps)
    if not gaps:
        return []
    return [f"qor_record_missing: {rel} {why}; re-run {harden_gate} so it "
            "records QoR, tool versions and its config hash"]


DRIFT_REPORT = "reports/precheck_drift.json"


def precheck_drift_verdict(ws: Path, max_age_d: float
                           ) -> tuple[list[str], dict | None]:
    """#512: the shuttle runs upstream's precheck, not the vendored one, so
    a tile ships only with a fresh passing drift verdict for today's pin.
    Returns (problems, verdict); the verdict is None unless it holds."""
    from datetime import datetime, timezone
    fix = (f"run `bin/eda python engine/scripts/precheck_drift.py --out "
           f"<workspace>/{DRIFT_REPORT}` and release again")
    try:
        doc = json.loads((ws / DRIFT_REPORT).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [f"precheck_drift_unrecorded: {DRIFT_REPORT} is missing; "
                + fix], None
    except (OSError, ValueError):
        return [f"precheck_drift_unrecorded: {DRIFT_REPORT} is not "
                "readable JSON; " + fix], None
    if not isinstance(doc, dict):
        doc = {}
    why = []
    pin = precheck_drift.vendored_pin()
    if doc.get("pin") != pin:
        why.append(f"it is for pin {str(doc.get('pin'))[:8]}, VENDORED.md "
                   f"pins {pin[:8]}")
    try:
        when = datetime.fromisoformat(str(doc.get("generated_at")))
        if when.tzinfo is None:
            raise ValueError("no time zone")
        age_d = (datetime.now(timezone.utc) - when).total_seconds() / 86400
    except ValueError:
        why.append("it has no readable generated_at")
    else:
        if age_d > max_age_d:
            why.append(f"it is {age_d:.1f} days old (bound {max_age_d:g})")
        elif age_d < -1 / 24:
            why.append("its generated_at is in the future")
    if doc.get("status") != "pass":
        kinds = sorted({v.get("kind") for v in doc.get("violations") or []
                        if isinstance(v, dict)} - {None})
        why.append(f"its status is {doc.get('status')!r}"
                   + (f" ({', '.join(kinds)})" if kinds else ""))
    if why:
        return [f"precheck_drift_unrecorded: {DRIFT_REPORT} does not hold: "
                + "; ".join(why) + "; " + fix], None
    return [], {"status": "pass", "pin": pin,
                "upstream_ref": doc.get("upstream_ref"),
                "head": doc.get("head"),
                "generated_at": doc.get("generated_at"),
                "report": DRIFT_REPORT}


def signoff_tools_problems(ws: Path, skill: str
                           ) -> tuple[list[str], dict]:
    """#517: each layout gate that ran (msde: its sides' too) must have
    recorded the klayout, magic and netgen it ran on, and they must be the
    release toolchain's. Returns (problems, {gate: tools it recorded})."""
    now = manifestlib.gate_tools()
    places = [("", ws, skill)]
    if skill == "msde":
        places += [(f"{side}/", ws / side, sk)
                   for side, sk in attest_mod.NESTED.items()]
    problems, held = [], {}
    for pre, where, sk in places:
        try:
            gates = json.loads((where / "state.json").read_text(
                encoding="utf-8")).get("gates") or {}
        except (OSError, ValueError):
            continue    # attest has refused a missing or bad state.json
        for g in manifestlib.SIGNOFF_TOOL_GATES.get(sk, ()):
            last = (gates.get(g) or {}).get("last")
            if not isinstance(last, dict):
                continue    # never ran: attest refuses that on its own
            name = pre + g
            tools = last.get("tools")
            if not isinstance(tools, dict):
                problems.append(
                    f"signoff_tools_mismatch: {name}'s record holds no "
                    "klayout/magic/netgen versions; re-run "
                    f"{name} on this toolchain")
                continue
            held[name] = {k: tools.get(k)
                          for k in manifestlib.SIGNOFF_TOOLS}
            for k in manifestlib.SIGNOFF_TOOLS:
                if tools.get(k) != now[k]:
                    problems.append(
                        f"signoff_tools_mismatch: {name} ran {k} "
                        f"{tools.get(k)}, the release toolchain has "
                        f"{now[k]}; re-run {name} on this toolchain")
    return problems, held


def engine_problems(ws: Path, skill: str) -> tuple[list[str], list[dict]]:
    """#434: which engine code each gate the block owes ran on, an msde
    block's sides included. A record of a gate the spec no longer asks for is
    left out: it can't be run again. Returns (problems, warnings): a record made with
    uncommitted engine edits is a problem, records from different code and
    records naming none are warnings."""
    places = [("", ws, skill)]
    if skill == "msde":
        places += [(f"{side}/", ws / side, sk)
                   for side, sk in attest_mod.NESTED.items()]
    problems: list[str] = []
    unnamed: list[str] = []
    here = statelib.engine_id()
    ran: dict[str, tuple[str, list[str]]] = {}
    if here:
        ran[here["tree"]] = (here["commit"], ["this release"])
    for pre, where, sk in places:
        try:
            gates = json.loads((where / "state.json").read_text(
                encoding="utf-8")).get("gates") or {}
        except (OSError, ValueError):
            continue    # attest has refused a missing or bad state.json
        for g in attest_mod.applicable_gates(sk):
            last = (gates.get(g) or {}).get("last")
            if (not isinstance(last, dict)
                    or attest_mod.not_applicable_reason(where, sk, g)):
                continue
            name, eng = pre + g, last.get("engine")
            if not isinstance(eng, dict) or not eng.get("tree"):
                unnamed.append(name)
                continue
            codes = [code for code in (eng, eng.get("end")) if code]
            for code in codes:
                ran.setdefault(code["tree"],
                               (code.get("commit"), []))[1].append(name)
            dirty = eng.get("dirty")
            if dirty:
                more = f" and {len(dirty) - 3} more" if len(dirty) > 3 else ""
                problems.append(
                    f"engine_uncommitted: {name} ran on engine code "
                    f"{' then '.join(code['tree'] for code in codes)} "
                    f"with uncommitted edits "
                    f"({', '.join(dirty[:3])}{more}); this release runs on "
                    f"{here['tree'] if here else 'code git cannot name'}. "
                    f"Commit or drop the edits and re-run {name}")
    if here and here["dirty"]:
        problems.append(
            f"engine_uncommitted: this release runs on engine code "
            f"{here['tree']} with uncommitted edits "
            f"({', '.join(here['dirty'][:3])}); commit or drop them first")
    warnings = []
    if len(ran) > 1:
        warnings.append({
            "kind": "engine_mixed", "file": "state.json",
            "msg": "the gates ran on different engine code: " + "; ".join(
                f"{tree} (commit {commit}): {', '.join(names)}"
                for tree, (commit, names) in ran.items())})
    if unnamed:
        warnings.append({
            "kind": "engine_unrecorded", "file": "state.json",
            "msg": "these records don't name the engine code they ran on: "
                   + ", ".join(unnamed)})
    return problems, warnings


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workspace", required=True, help="block workspace")
    ap.add_argument("--max-report-age-h", type=float, default=24.0)
    ap.add_argument("--max-drift-age-d", type=float, default=7.0,
                    help="oldest precheck drift verdict a tile may ship "
                    "with, in days (#512)")
    ap.add_argument("--tt-repo", help="the Tiny Tapeout repo to stage and "
                    "check (default: <workspace>/release/tt)")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)

    ws = Path(args.workspace)
    att, problems = attest_mod.build(ws, max_report_age_h=args.max_report_age_h,
                                     release=True)
    skill = checklib.load_json(ws / "state.json", "state.json").get("skill")
    if skill == "msde":
        nested = attest_mod.nested_problems(ws)
        if nested:
            att, problems = None, problems + nested
    uncommitted, engine_warnings = engine_problems(ws, skill)
    if uncommitted:
        att, problems = None, problems + uncommitted
    # A hardened tile ships through a TT workflow: the GDS it ships must be
    # the one the gates signed off (ttship.py), and every file in the tree
    # must be held by a gate record (manifestlib.py). Staged even when the
    # gates refuse, so the tree that would ship is there to look at.
    tt_record = None
    harden = ttship.HARDEN_DIR.get(skill)
    is_tile = harden and (ws / harden / "config.json").is_file()
    repo = Path(args.tt_repo) if args.tt_repo else ws / "release" / "tt"
    entries: list[dict] = []
    try:
        waivers = attest_mod.load_waivers(ws)
    except ValueError:
        waivers = []    # attest.build above has already refused on this
    if is_tile:
        # #164: what the harden handed on is what it recorded: a LEF, SDF or
        # SPEF swapped since reads here, though no gate's inputs hold it
        harden_gate = manifestlib.HARDEN_GATE[skill]
        swapped = statelib.harden_outputs_changed(
            ws, skill, harden_gate, statelib.load_map())
        if swapped:
            att, problems = None, problems + [
                f"harden_output_changed: {c['kind']} ({c['path']}) is not what "
                f"{harden_gate} recorded in {c['record']} when it passed; "
                f"re-run {harden_gate}" for c in swapped]
        missing = qor_record_problems(ws, harden_gate)
        if missing:
            att, problems = None, problems + missing
        drift, verdict = precheck_drift_verdict(ws, args.max_drift_age_d)
        if drift:
            att, problems = None, problems + drift
        tools_off, tools = signoff_tools_problems(ws, skill)
        if tools_off:
            att, problems = None, problems + tools_off
        ship, tt_record = ttship.release_check(ws, repo, skill=skill)
        if ship:
            att, problems = None, problems + ship
        if tt_record is not None:
            tt_record["precheck_drift"] = verdict
            tt_record["signoff_tools"] = tools
        if tt_record:
            entries, untied = manifestlib.deliverables(ws, skill, repo, tt_record,
                                                       waivers)
            if untied:
                att, problems = None, problems + untied
    # issue #89: every vde `check: measure` bound is read from the gate
    # record it names; a bound it misses, or a number nobody recorded,
    # refuses the release (missing is never a pass)
    measures = []
    if skill == "vde":
        spec = speclib.load_spec(ws / "spec" / "spec.yaml")
        measures = measurelib.evaluate(ws, spec)
    elif skill == "msde" and (ws / "digital" / "spec" / "spec.yaml").is_file():
        # digital deferred these to here: cosim runs after its release, and
        # attest above has required this block's cosim fresh and passing
        spec = speclib.load_spec(ws / "digital" / "spec" / "spec.yaml")
        measures = measurelib.nested_msde_rows(ws / "digital", spec)
    measure_violations = [
        checklib.violation(
            "release", "error", "spec/spec.yaml", None,
            "measure_out_of_bounds" if m["status"] == "fail"
            else "measure_missing", [m["req"]] if m["req"] else [],
            f"{m['req']} {m['name']} ({m['source']}): "
            + (m["why"] if m["status"] == "fail"
               else f"no value: {m['why']}"), "measurelib")
        for m in measures if m["status"] in ("fail", "missing")]
    private, private_scan = committed_private(ws)
    if measure_violations or private:
        att = None
    # #513: only a release that would pass is worth a clean copy
    stale_copy, clean_scan = [], None
    if att is not None:
        stale_copy, clean_scan = clean_checkout(ws, att)
        if stale_copy:
            att = None
    violations = measure_violations + private + stale_copy + [
        checklib.violation("release", "error", None, p.split(":", 1)[0]
                           if ":" in p else None,
                           "nested_not_released" if p.startswith("nested_")
                           else "v1_carve_out_at_release"
                           if p.startswith("v1_carve_out_at_release")
                           else "tt_ship_mismatch" if p.startswith("tt_")
                           else "harden_output_changed"
                           if p.startswith("harden_output_changed")
                           else "deliverable_untied"
                           if p.startswith("deliverable_untied")
                           else "qor_record_missing"
                           if p.startswith("qor_record_missing")
                           else "precheck_drift_unrecorded"
                           if p.startswith("precheck_drift_unrecorded")
                           else "signoff_tools_mismatch"
                           if p.startswith("signoff_tools_mismatch")
                           else "engine_uncommitted"
                           if p.startswith("engine_uncommitted")
                           else "gate_not_ready", [], p, "attest")
        for p in problems
    ]
    manifest = None
    if is_tile:
        manifest = manifestlib.write(
            ws, repo, skill, entries, tt_record or {}, att,
            [v["msg"] for v in violations], waivers)
        if att is not None:
            sealed = {k: v for k, v in tt_record.items() if k != "sources"}
            att = with_tt_submission(att, {
                **sealed, "manifest": manifestlib.PATH,
                "manifest_sha256": manifest["manifest_sha256"]})

    facts: dict = {}
    if att is not None:
        path = attest_mod.write_attestation(ws, att)
        waived = sorted(c["gate"] for c in att["checks"] if c.get("waived"))
        facts = {
            "attestation": str(path.relative_to(ws)),
            "attestation_sha256": att["attestation_sha256"],
            "disposition": attest_mod.disposition(ws)["disposition"],
            "waived": waived,
        }
    if tt_record is not None:
        facts["tt_submission"] = {k: v for k, v in tt_record.items()
                                  if k != "sources"}
    if manifest is not None:
        facts["manifest"] = manifestlib.PATH
        facts["manifest_released"] = manifest["released"]
    if measures:
        facts["measures"] = measures
    facts["private_scan"] = private_scan
    if clean_scan is not None:
        facts["clean_checkout"] = clean_scan
    # A tile that opts out of the pad reset synchroniser is never released
    # quietly: the opt-out is a named warning in the record and on stderr.
    warnings = pad_reset_warnings(ws, skill) + engine_warnings
    if warnings:
        facts["warnings"] = warnings
        for w in warnings:
            print(f"WARNING {w['kind']}: {w['msg']}", file=sys.stderr)

    # stamp() hashes exactly this path as input_digest; gate.py's own
    # record_gate cross-checks that against invalidation.yaml's gate_inputs
    # kinds[0] for this skill's release row (input_path above) - so an
    # /ade block, which has no rtl/, still records its release pass.
    payload = checklib.report(SCRIPT, input_path(ws), violations, **facts)
    return payload, args.out



def main(argv=None) -> int:
    return checklib.cli_wrap(SCRIPT, lambda: run(argv), argv)


if __name__ == "__main__":
    raise SystemExit(main())
