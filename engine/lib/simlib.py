"""simlib.py - ngspice bench plumbing for the analog engine (docs/design.md
1.3, 1.5, "### M8."): `.bounds.json` sidecars, `.measure` parsing, deck
templating for corners/sizing, and ngspice failure detection.

Ported from /hwde's scripts/lib/simlib.py in BEHAVIOR, not mechanism. hwde
drives ngspice IN-PROCESS through InSpice's shared-library binding
(NgSpiceShared) and never even inspects an exit code - failure there is
bounds-driven only, off measures parsed from ngspice's own stdout and a
`.measure ... failed!` line parsed from stderr (load_bounds/compare_bounds/
parse_measures/parse_failed_measures below are that logic, carried over
near verbatim - the sidecar shape and the two regexes are unchanged).
chip-flow shells out through `eda ngspice -b <deck>` instead (design.md
1.2's launcher; 1.3: "now through `eda ngspice -b`"), which drops the whole
InSpice/DLL layer but ALSO drops the one thing an in-process binding gave
hwde for free: a Python exception on a bad run. CLI batch ngspice hands
back nothing but text and an exit code - and the exit code lies.

Confirmed empirically against this box's real gf180mcuD models, not a
guess (see docs/spikes/dcosim.md for the earlier, related finding under a
different bridge): a MOSFET gate left floating (no DC path to any supply)
drives ngspice through "singular matrix" -> "Dynamic gmin stepping
failed" -> "True gmin stepping failed" -> "source stepping failed" - every
one of those a WARNING on stderr, never an Error - and ngspice still
finishes the requested `.op`, prints v(d) and v(floatgate) as if nothing
happened, and exits 0. A truly unresolvable model name (a real parse-time
error) DOES exit nonzero with an "Error:" line on stderr - but nothing
about the exit code alone lets a caller tell a clean run, a recovered-but-
meaningless run, and a real parse failure apart from each other without
reading the text. ENGINE_ERROR_PATTERNS below is the new safety net this
gate needs that hwde's PCB-level (op-amp/divider/zener) benches never had
to build: gate.py's own contract ("a gate whose tool could not run is exit
2, never a pass") and this milestone's specific brief both require that a
run which errored, failed to converge, or produced a measure it never
printed must fail the sim gate - not merely look clean because ngspice
said so.

Deck templating (materialize, new at M8): a bench/netlist file is plain
SPICE with `{{TOKEN}}` placeholders - `{{PDK}}` (the PDK root, e.g. for a
`.lib '{{PDK}}/libs.tech/ngspice/sm141064.spice' {{CORNER}}` line),
`{{CORNER}}` (an ngspice `.lib` section name from corners.yaml: typical,
ss, ff, sf, fs), `{{RES_CORNER}}`/`{{MIM_CORNER}}` (the PDK's passive
sections, res_<p>/mimcap_<p>, p from corners.passive_of), `{{TEMP_C}}`, `{{VDD}}`, and `{{SIZING}}` (a generated
`.param name=value ...` line built from a block's optional sizing/
sizing.yaml, section 4's optimise target - empty when the block has none).
Double braces are deliberate: ngspice's OWN expression syntax is a single
`{expr}` (e.g. `w={wn}`), so `{{...}}` cannot collide with real SPICE.
"""
from __future__ import annotations

import math
import os
import re
import subprocess
from pathlib import Path

from checklib import CheckError, load_json, violation

# ---------------------------------------------------------------- measures

# Ported verbatim from hwde's simlib.py (module docstring above):
#   "  Measurements for Transient Analysis" opens a results block; the next
#   non-matching, non-blank line closes it. Confirmed against this box's own
#   ngspice: a real run prints exactly "  Measurements for Transient
#   Analysis" (also "... for DC Analysis", "... for AC Analysis").
_MEASURE_HEADER = re.compile(r"^\s*Measurements for\b", re.IGNORECASE)
_MEASURE_LINE = re.compile(
    r"^\s*([A-Za-z_][\w.]*)\s*=\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)")
# "pm_deg = " - a bench that echoes a measure whose .meas failed prints the
# name with no value. It is not a result (the measure stays missing), but
# it must not close the block: the echoes after it are still results.
_EMPTY_LINE = re.compile(r"^\s*[A-Za-z_][\w.]*\s*=\s*$")
# ".measure tran never_happens find v(d) when v(d)=99 failed!" (stderr) -
# confirmed verbatim against this box's real ngspice output.
_FAILED_LINE = re.compile(
    r"^\s*\.meas(?:ure)?\s+\S+\s+(\S+)\s.*failed!\s*$", re.IGNORECASE)


def parse_measures(stdout_text: str) -> dict[str, float]:
    """{measure_name.lower(): value} from ngspice's own `.measure` results
    block(s) in stdout. Ported from hwde's simlib.parse_measures."""
    measures: dict[str, float] = {}
    in_block = False
    for line in stdout_text.splitlines():
        if _MEASURE_HEADER.match(line):
            in_block = True
            continue
        if not in_block:
            continue
        m = _MEASURE_LINE.match(line)
        if m:
            measures[m.group(1).lower()] = float(m.group(2))
            continue
        if line.strip() and not _EMPTY_LINE.match(line):
            in_block = False
    return measures


# "t_settle_rise = not_settled" (stdout, anywhere) - a step bench's own
# verdict that the output never settled inside its window, so it has no
# settling time to print (skills/ade/templates/step_settle_tb.cir). A
# number clamped to the window would read as a real, merely slow, result.
_UNSETTLED_LINE = re.compile(r"^\s*([A-Za-z_][\w.]*)\s*=\s*not_settled\b",
                             re.IGNORECASE | re.MULTILINE)


def parse_unsettled(stdout_text: str) -> set[str]:
    """{measure_name.lower(), ...} the bench itself reported not_settled."""
    return {m.group(1).lower() for m in _UNSETTLED_LINE.finditer(stdout_text)}


def parse_failed_measures(stderr_text: str) -> set[str]:
    """{measure_name.lower(), ...} whose FIND/WHEN trigger was never met -
    ngspice reports this on STDERR, not stdout (confirmed empirically).
    Ported from hwde's simlib.parse_failed_measures."""
    return {m.group(1).lower() for line in stderr_text.splitlines()
           for m in [_FAILED_LINE.match(line)] if m}


# ------------------------------------------------------------ engine errors

# New at M8 (no /hwde precedent - see module docstring). Every pattern here
# was either produced by a real `eda ngspice -b` run against this box's own
# gf180mcuD models (singular_matrix, gmin/source stepping, unknown_subckt,
# empty_netlist - all confirmed live) or is documented, well-known ngspice
# failure text this box has not needed to reproduce locally yet
# (timestep_too_small, trouble_with_node - both named in docs/spikes/
# dcosim.md's own real gf180 convergence failure under a different bridge;
# too_many_iterations, no_such_device, no_such_node). Matched case-
# insensitively against stdout+stderr combined - ngspice is not consistent
# about which stream a given message lands on (unknown-model errors and the
# floating-node warnings above both went to stderr in practice, but nothing
# guarantees every build/version agrees).
ENGINE_ERROR_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"singular matrix", re.I), "singular_matrix"),
    # not matched here: a failed gmin step is an error only when no later
    # step of its own operating-point search converged (gmin_unrecovered)
    (re.compile(r"source stepping failed", re.I), "source_stepping_failed"),
    (re.compile(r"timestep too small", re.I), "timestep_too_small"),
    (re.compile(r"trouble with node", re.I), "convergence_trouble"),
    (re.compile(r"too many iterations", re.I), "too_many_iterations"),
    (re.compile(r"no such device", re.I), "no_such_device"),
    (re.compile(r"no such node", re.I), "no_such_node"),
    (re.compile(r"unknown subckt", re.I), "unknown_subckt"),
    (re.compile(r"unknown model", re.I), "unknown_model"),
    (re.compile(r"incomplete or empty netlist", re.I), "empty_netlist"),
    (re.compile(r"simulation interrupted", re.I), "simulation_interrupted"),
    (re.compile(r"^\s*error[: ]", re.I | re.M), "ngspice_error"),
    # run_ngspice's own marker. Brief: "a timeout must stay a refusal, never
    # a pass" - even when every .measure printed before the run hung
    (re.compile(r"^\[sim_run\] timed out after", re.M), "sim_timeout"),
]


# ngspice's operating-point search (cktop.c) falls through dynamic gmin ->
# true (or spice3) gmin -> source stepping, printing "<step> failed" for each
# one that gives up and "<step> completed" for the one that converges. A
# "Dynamic gmin stepping failed" followed by "True gmin stepping completed"
# is a converged op, and whether the first step fails at all can turn on
# netlist element order (magic orders a PEX netlist differently between
# extractions of the same GDS), so a failed gmin step counts only when no
# later step of the same search completed. A search starts at "Starting
# dynamic gmin stepping". ngspice prints all of these on one stream, so
# their order in stdout+stderr combined is the order they happened in.
_GMIN_FAILED = re.compile(r"gmin stepping failed", re.I)
_STEPPING_COMPLETED = re.compile(r"stepping completed", re.I)
_SEARCH_START = re.compile(r"starting dynamic gmin stepping", re.I)


def gmin_unrecovered(text: str) -> bool:
    """True when some "gmin stepping failed" in `text` is not followed by a
    "... stepping completed" before the next op search starts or the text
    ends."""
    pending = False
    for line in text.splitlines():
        if _SEARCH_START.search(line):
            if pending:
                return True
        elif _GMIN_FAILED.search(line):
            pending = True
        elif _STEPPING_COMPLETED.search(line):
            pending = False
    return pending


def detect_engine_errors(text: str) -> list[str]:
    """Sorted, deduplicated list of ENGINE_ERROR_PATTERNS kinds found in
    `text` (stdout+stderr combined), plus gmin_stepping_failed when a
    failed gmin step was never recovered (gmin_unrecovered). Empty means no
    known failure text was seen - NOT proof the run is trustworthy on its
    own; callers still run compare_bounds() over whatever measures did come
    back."""
    kinds = {kind for pat, kind in ENGINE_ERROR_PATTERNS if pat.search(text)}
    if gmin_unrecovered(text):
        kinds.add("gmin_stepping_failed")
    return sorted(kinds)


def engine_error_violations(check: str, testbench: str, corner: str,
                            kinds: list[str], detail: str) -> list[dict]:
    return [violation(check, "error", testbench, None,
                      f"sim_engine_error_{k}", [corner],
                      f"ngspice reported {k.replace('_', ' ')} at corner "
                      f"{corner!r}: {detail}", "ngspice")
           for k in kinds]


# -------------------------------------------------------------------- bounds

# the units a bound's `sensitivity_abs` may be declared in: time, voltage,
# current - the three a deck's own resolution can be read for
SENSITIVITY_UNITS = ("s", "V", "A")


def load_bounds(path: Path) -> list[dict]:
    """Load+validate a `.bounds.json` sidecar. Ported from hwde's
    simlib.load_bounds: a non-empty JSON list of {measure, min?, max?,
    severity?, msg?, corners?} - at least one of min/max required, each a
    finite non-bool number when present, severity in {error, warning}
    (default error), corners "all" (the default) or a non-empty list of
    corner names the bound is scored at (a spec measure scored at `[tt]`
    only). An optional `sensitivity` (a finite number > 0, a relative
    change) is not a pass bound: no sim gate reads it, only bench_strength
    does (check_bench_strength.py). Nor is an optional `sensitivity_abs`
    (a finite number > 0, an absolute change in the measure's own units),
    which needs `sensitivity_unit` beside it: "s", "V" or "A". An
    optional `pad` ("both", the default, "bare" or "pad") is the ua pad
    condition the bound is scored in when the spec lists ua_pins
    (padlib.scored_in)."""
    data = load_json(path, "bounds sidecar")
    if not isinstance(data, list) or not data:
        raise CheckError(f"{path}: bounds sidecar must be a non-empty JSON "
                         "list")
    out = []
    for i, entry in enumerate(data):
        if not isinstance(entry, dict) or not entry.get("measure"):
            raise CheckError(f"{path}[{i}]: needs a non-empty 'measure'")
        name = entry["measure"]
        has_min, has_max = "min" in entry, "max" in entry
        if not has_min and not has_max:
            raise CheckError(f"{path}[{i}] ({name}): needs 'min' and/or 'max'")
        for key in ("min", "max"):
            if key not in entry:
                continue
            v = entry[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not math.isfinite(v):
                raise CheckError(f"{path}[{i}] ({name}): {key!r} must be a "
                                 "finite number")
        if "sensitivity" in entry:
            v = entry["sensitivity"]
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not math.isfinite(v) or v <= 0:
                raise CheckError(f"{path}[{i}] ({name}): 'sensitivity' must "
                                 "be a finite number > 0 (a relative change)")
        if "sensitivity_abs" in entry or "sensitivity_unit" in entry:
            v = entry.get("sensitivity_abs")
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not math.isfinite(v) or v <= 0:
                raise CheckError(f"{path}[{i}] ({name}): 'sensitivity_abs' "
                                 "must be a finite number > 0 (an absolute "
                                 "change in the measure's own units)")
            if entry.get("sensitivity_unit") not in SENSITIVITY_UNITS:
                raise CheckError(f"{path}[{i}] ({name}): 'sensitivity_abs' "
                                 "needs 'sensitivity_unit' beside it, one of "
                                 f"{', '.join(SENSITIVITY_UNITS)}")
        sev = entry.get("severity", "error")
        if sev not in ("error", "warning"):
            raise CheckError(f"{path}[{i}] ({name}): severity must be "
                             "'error' or 'warning'")
        corners = entry.get("corners", "all")
        if not (corners == "all" or (isinstance(corners, list) and corners
                                     and all(isinstance(c, str) and c
                                             for c in corners))):
            raise CheckError(f"{path}[{i}] ({name}): corners must be 'all' "
                             "or a non-empty list of corner names")
        if entry.get("pad", "both") not in ("both", "bare", "pad"):
            # padlib.PAD_SCOPES: the ua pad condition the bound is scored
            # in, for a spec with ua_pins (padlib.scored_in)
            raise CheckError(f"{path}[{i}] ({name}): pad must be 'both' "
                             "(the default), 'bare' (scored with no ua "
                             "pad model only) or 'pad'")
        out.append({**entry, "severity": sev})
    return out


def scored_at(bound: dict, corner) -> bool:
    """Whether `bound` is scored at a corner: its `corners` is absent or
    "all", or a list that holds any name of that corner. `corner` is the
    corner's every name (corners.names_of - `tt` is also `tt_27c`, but
    `tt_pss` is not) or one bare name, which then must match exactly.
    compare_bounds, sim_run's bench skip, optimise and bench_strength all
    decide it here, so they can never disagree on a corner name."""
    names = {corner} if isinstance(corner, str) else set(corner)
    scope = bound.get("corners", "all")
    return scope == "all" or not names.isdisjoint(scope)


def compare_bounds(bounds: list[dict], measures: dict[str, float],
                   testbench: str, corner: str = "tt",
                   failed_measures: set[str] | None = None,
                   check: str = "sim",
                   unsettled: set[str] | None = None,
                   names=None) -> list[dict]:
    """Ported from hwde's simlib.compare_bounds, `corner` added (every
    finding names which corner it failed at - sim_pvt runs several).

    A bound whose measure name is not in `measures` is `sim_measure_missing`
    at that bound's own severity - this is what makes "a measure it never
    printed" a failure rather than a silent pass, whether ngspice never ran
    the `.measure` at all or explicitly reported it FAILED (failed_measures,
    from parse_failed_measures - distinguished only in the message text,
    the fault either way).

    A bound with a `corners` list that names the corner by none of its
    `names` (corners.names_of; just `corner` when not given) is skipped
    outright - not scored, not missing - so a tt-only measure is never
    checked at ss; absent or "all" scores it at every corner."""
    failed_measures = failed_measures or set()
    out: list[dict] = []
    for b in bounds:
        if not scored_at(b, names or corner):
            continue
        name = b["measure"]
        key = name.lower()
        if key in failed_measures:
            out.append(violation(
                check, b["severity"], testbench, None, "sim_measure_missing",
                [name, corner],
                f"{name} @ {corner}: ngspice reported the .measure trigger/"
                "target condition was never met ('failed!') - never "
                "printed a value", "ngspice"))
            continue
        if key in (unsettled or ()):
            # parse_unsettled(): the bench says there is no number to score
            out.append(violation(
                check, b["severity"], testbench, None, "sim_not_settled",
                [name, corner],
                f"{name} @ {corner}: did not settle within the bench's "
                "window - no settling time to report", "ngspice"))
            continue
        if key not in measures:
            out.append(violation(
                check, b["severity"], testbench, None, "sim_measure_missing",
                [name, corner],
                f"{name} @ {corner}: not present in ngspice's output - "
                "never printed", "ngspice"))
            continue
        val = measures[key]
        lo, hi = b.get("min"), b.get("max")
        out_of_range = (not math.isfinite(val)
                       or (lo is not None and val < lo)
                       or (hi is not None and val > hi))
        if out_of_range:
            out.append(violation(
                check, b["severity"], testbench, None, "sim_bound_fail",
                [name, corner],
                f"{name} @ {corner} = {val:.6g} outside bound "
                f"[{lo if lo is not None else '-inf'}, "
                f"{hi if hi is not None else '+inf'}]"
                + (f" ({b['msg']})" if b.get("msg") else ""), "ngspice"))
    return out


# ------------------------------------------------------------- deck templates

_PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")


def materialize(template_text: str, subs: dict[str, str]) -> str:
    """Replace every `{{TOKEN}}` with subs[TOKEN]; a token the caller did
    not supply raises CheckError (a bench referencing a placeholder
    sim_run.py never filled in is a broken bench, not a silently-blank
    one)."""
    def repl(m: re.Match) -> str:
        key = m.group(1)
        if key not in subs:
            raise CheckError(
                f"deck template references {{{{{key}}}}} with no "
                "substitution provided")
        return str(subs[key])
    return _PLACEHOLDER_RE.sub(repl, template_text)


def sizing_param_line(sizing: dict) -> str:
    """A `.param name=value ...` line from a sizing/sizing.yaml mapping
    ({name: {value, min?, max?}} - engine/scripts/optimise.py's own shape).
    Empty sizing -> a harmless comment, so `{{SIZING}}` always resolves to
    valid SPICE."""
    if not sizing:
        return "* no sizing overrides"
    parts = []
    for name, spec in sizing.items():
        val = spec["value"] if isinstance(spec, dict) else spec
        parts.append(f"{name}={val!r}" if isinstance(val, str)
                     else f"{name}={val:.6g}")
    return ".param " + " ".join(parts)


# ------------------------------------------------------------------- running

def run_ngspice(eda_bin: Path, deck_path: Path, cwd: Path,
                timeout: float, threads: int | None = None
                ) -> tuple[str, str, int]:
    """Run `eda ngspice -b <deck>`, returning (stdout, stderr, returncode).
    `threads` caps the OpenMP threads of this one run (default: ngspice's
    own spinit, 8): a pool of runs gives each one, since extra threads on a
    busy box wait on each other. The measures are the same either way.
    NEVER interpreted here - every caller must run detect_engine_errors()
    and compare_bounds() over the text regardless of returncode (module
    docstring: the exit code lies)."""
    # absolute: a relative deck path (a relative --workspace) would be
    # resolved against cwd a second time and ngspice would open nothing
    deck_path = Path(deck_path).resolve()
    # OMP_THREAD_LIMIT is a ceiling on whatever spinit's num_threads asks for
    env = ({**os.environ, "OMP_THREAD_LIMIT": str(threads)} if threads
           else None)
    try:
        proc = subprocess.run(
            [str(eda_bin), "ngspice", "-b", str(deck_path)], cwd=str(cwd),
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, env=env)
        return proc.stdout or "", proc.stderr or "", proc.returncode
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else (
            exc.stdout.decode("utf-8", "replace") if exc.stdout else "")
        err = exc.stderr if isinstance(exc.stderr, str) else (
            exc.stderr.decode("utf-8", "replace") if exc.stderr else "")
        return out, err + f"\n[sim_run] timed out after {timeout:g}s", -1
