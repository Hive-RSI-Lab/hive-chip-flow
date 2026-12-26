#!/usr/bin/env python
"""check_timing.py - the timing gate (docs/design.md 1.5, "### M4.").

    check_timing.py --workspace DIR [--out FILE]

Independently re-runs OpenSTA (`eda sta`, never LibreLane's own built-in
timing checker - the design's whole point in separating this from `harden`
is a second, independent signoff on what the hardening tool claims) on the
hardened netlist, once per corner LibreLane actually produced
(`harden/runs/run/final/lib/<corner>/`), linked against the PDK's own
standard-cell liberty for that corner (engine/lib/ttlib.py's
`stdcell_liberty_path` - NOT the per-corner file under that same `lib/`
directory, which is the hardened macro's own abstracted timing view, not
the cell library) with the matching SPEF for parasitics and the flow's own
signoff SDC for constraints.

The SDC is evaluated per corner, as LibreLane's own signoff STA
(OpenROAD.STAPostPNR) evaluates it: the file its config names
(SIGNOFF_SDC_FILE, else PNR_SDC_FILE, else FALLBACK_SDC - LibreLane's
base.sdc), read with every key of the run's resolved config
(`harden/runs/run/resolved.json`) set in `::env` the way LibreLane's
TclStep exports it, plus SCRIPTS_DIR, OPENLANE_SDC_IDEAL_CLOCKS=0 and
read_current_sdc's compatibility names. Never `final/sdc`: that is one
step's write_sdc of the constraints as they came out for whichever corner
that step loaded, so an SDC that picks a value per corner (a clock period
from the loaded liberty's name) would be frozen at one corner's value and
timed wrong at the others. A path under the run's DESIGN_DIR is read from
this workspace's harden/ (the workspace may have moved since harden ran).

Passes when every corner's worst setup AND hold slack is >= 0 and
`report_check_types` finds no max-slew/max-cap/max-fanout violator
(gates.yaml's `timing` row). Fault this gate must catch: "a chain that
misses the spec's clock" (docs/design.md 1.5) - a design whose slowest
corner runs the clock period into negative setup slack. A DIFFERENT fault
this gate catches: a corner whose worst slack is INF, not negative - the
SDC's clock reaches no path at all (a block clocked from a tt_pins bit the
template's default CLOCK_PORT does not name), which run() reports as a
`clock_unconstrained` violation rather than letting `inf >= 0` pass it
silently.

Signoff checks beyond slack (issues #70, #72), each a finding of its own
because a design can meet setup and hold everywhere and still fail them:
  - OpenSTA `check_setup` (PrimeTime's check_timing): an unclocked
    register/latch pin (`unclocked_register` - one register bank clocked
    from a divider flop no create_generated_clock names, while the rest of
    the design has finite slack), an unconstrained endpoint
    (`unconstrained_endpoint`), a generated clock with no path to its
    master (`generated_clock_unreachable` - the SDC keyed it on a pin a
    rename moved) and a combinational loop (`combinational_loop`). A
    register pin reached by several clocks is recorded as a fact
    (`multiple_clock` in the corner payload), not a failure: a clock mux
    does exactly that on purpose. spec.yaml `timing.unconstrained_ok` (a
    list of pin/port names, glob patterns allowed) waives endpoints
    that are meant to be unconstrained.
  - `report_check_types -min_pulse_width -min_period
    -clock_gating_setup -clock_gating_hold`: a clock phase shorter than a
    flop's liberty min_pulse_width (`min_pulse_width_violation`), a clock
    period under a cell's min_period (`min_period_violation`), a clock
    gate whose enable misses its gating check (`clock_gating_violation`).
    OpenSTA 3.1.0 has no counters for these, so each runs in its own
    marked section and the gate insists on seeing the closing marker.
  - `report_check_types -recovery` / `-removal` (issue #195): an
    asynchronous reset/set release too late (`recovery_violation`) or too
    early (`removal_violation`) for a flop's liberty recovery/removal
    check - a reset synchroniser removed, or delay added on its output.
    OpenSTA would otherwise fold these into the worst setup/hold slack and
    name a late reset release a setup violation, so the worst slack is
    read with sta_recovery_removal_checks_enabled off (setup and hold
    only) and these get their own marked sections, one item per violating
    endpoint pin.
  - an async reset release with no check at all (issue #555,
    `async_release_untimed`): a flop's async set/reset pin that only an
    unconstrained path reaches (a reset input with no set_input_delay, or
    a set_false_path on it) gets no recovery/removal check and, in
    OpenSTA 3.1.0, no check_setup line either, so it passed silently. The
    routed netlist (read with yosys, reset synchronisers found by cdclib)
    names every flop async pin that must be timed - not a synchroniser
    stage's own (released asynchronously by design), not a latch's, not
    one tied to a constant - and each corner lists the async pins that
    have a constrained path; one missing from that list is an error.
    timing.unconstrained_ok does not cover it.
  - an ideal clock after CTS (issue #145, `ideal_clock`): the SDC is read
    with read_current_sdc's propagation fallback (no set_/
    unset_propagated_clock in it -> every clock propagated, as LibreLane
    times it), then any clock with a source that is still not propagated
    is a finding. A virtual clock (no source) is skipped.
  - clock uncertainty against a declared jitter budget (issue #73):
    spec.yaml `clock.jitter` (engine/lib/clock_budget.py) names a clock's
    source jitter, and each corner reads back the setup uncertainty the
    SDC left on every clock (write_sdc of the applied constraints - OpenSTA
    3.1.0 has no Tcl getter - between its own markers). A budgeted clock
    whose uncertainty is below ps_rms x sigma x growth(cycles) is
    `clock_uncertainty_below_budget`; a budget on a clock the SDC never
    makes is `clock_jitter_unknown_clock`; a budget whose `source` file is
    not under the workspace is `clock_jitter_source_missing`, one whose
    source gives no ps_rms figure (clock_budget.source_ps_rms) is
    `clock_jitter_source_unreadable`, and one whose declared ps_rms is
    under that figure is `clock_jitter_below_source` (#535). A clock with
    no budget keeps whatever the SDC sets; the read-back is in each
    corner's `clock_uncertainty_ns` either way.
  - per-clock slack floors (issue #497): each corner records every SDC
    clock's own worst setup and hold slack (`clocks` in the corner
    payload: the paths that clock captures, recovery/removal off as for
    the overall slack; null when it captures none). spec.yaml
    `timing.min_slack_ns` ({clock: {setup?: ns, hold?: ns}}) holds a
    clock to a margin above 0: a side under its floor at any corner is
    `clock_slack_below`, a floor on a clock the SDC never makes is
    `clock_slack_unknown_clock`, a floored side with no path is
    `clock_slack_no_path`. spec_lint refuses a floor on a clock spec.yaml
    declares nowhere (clock.domains or clock.jitter).
  - a crosstalk (Miller) bound (issue #76): OpenSTA has no SI engine, so
    after the plain pass each corner re-reads its SPEF with
    -keep_capacitive_coupling, the max (setup) side at coupling factor
    2.0 (every aggressor switching against the victim) and the min (hold)
    side at 0.0 (every aggressor switching with it), and takes the worst
    setup and hold slack again. Both sides move the same way OCV does - a
    setup check's launch reads the doubled caps and its capture clock the
    vanished ones, a hold check the reverse - so the bound is pessimistic,
    with no timing windows. Each corner's `si_bound_setup_ws` and
    `si_bound_hold_ws` are facts; a negative one is `si_bound_violation`,
    naming up to 20 failing startpoint -> endpoint paths, at the severity
    gates.yaml's timing row sets in `si_bound` (`error` since #476 timed
    the corpus with it; `warning` when the row names none). spec.yaml
    `timing.si_bound_waived` ({endpoint: reason}, the reason non-empty)
    excuses named endpoints: a side whose every failing path ends at one
    passes, and the hits are in each corner's `si_bound_waived_hit`.
  - a second extractor on the critical nets (issue #77): the SPEF every
    corner reads is OpenRCX's alone, so on one nominal corner
    (nom_tt_025C_3v30, else the first nom_*) the 20 nets on the worst
    setup and hold paths are extracted again with magic (pexlib, from the
    routed DEF over the tech and cell LEFs, under log/timing_work/) and
    each net's total C and R is set against the SPEF's (magic with its
    sidewall rules calibrated to a field solve, #395). A net whose C
    (magic's less 0.4 fF a pin) is apart by more than 1.5x and 1 fF,
    either way round, or whose R is apart by more than 40 % and 10 ohm,
    is named in one `pex_mismatch` finding, at the severity gates.yaml's
    timing row sets in `pex_xcheck` (`error`; `warning` when the row
    names none). The per-net ratios are in
    the report's `pex_xcheck` either way; a magic run that does not
    finish is an error, never a pass.

Failure classification (the same three-way split check_harden.py uses):
  - no `harden/runs/run/final/` at all -> CheckError (harden has not run;
    never a pass masquerading as "nothing to check").
  - `eda sta` for a corner times out, crashes, or exits with no parseable
    "worst slack" line, or with no slew/cap/fanout counts line ->
    CheckError (a launcher/tool failure is a refusal, never recorded as a
    plain slack violation the fix loop could waive as "just timing", and
    never a pass on a check that did not run).
  - every corner's STA completes and reports a negative slack, an infinite
    (unconstrained) slack, or a reported violator -> a `violations`
    finding, exit 1. An infinite slack is never recorded in the `corners`
    payload as `Infinity` (not valid JSON) - `None` instead.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import math
import re
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ENGINE = SCRIPTS.parent
REPO = ENGINE.parent
sys.path.insert(0, str(ENGINE / "lib"))
import checklib  # noqa: E402
import clock_budget  # noqa: E402
import pexlib  # noqa: E402
import speclib  # noqa: E402
import cdclib  # noqa: E402
import ttlib  # noqa: E402
import yamlio  # noqa: E402
from checklib import CheckError  # noqa: E402

SCRIPT = "check_timing"
EDA_BIN = REPO / "bin" / "eda"
# A wall ceiling only, ten times the old fixed limit: the tool is ended
# sooner when it stops making progress (checklib.STALL_S).
TIMEOUT_S = 1200.0
# OpenSTA prints "worst slack max INF" when no clock reaches any path (the
# SDC's clock is on a port the design never uses as one): a parseable
# result, but an unconstrained one - run() turns it into a finding.
SLACK_RE = re.compile(
    r"worst slack (max|min)\s+(-?(?:[0-9.]+(?:e-?[0-9]+)?|INF))\b")
# The crosstalk bound (#76): its own section after every other one, so the
# plain worst-slack lines are read from the output before SI_BEGIN only.
# The factor is applied only with -keep_capacitive_coupling (a plain
# read_spef grounds each coupling cap at 1.0 whatever the factor), and a
# -max/-min read_spef replaces that side's parasitics from the plain pass.
SI_BEGIN = "chipflow_si_bound_begin"
SI_END = "chipflow_si_bound_end"
SI_PATH_MARK = "chipflow_si_path"
SI_SETUP_FACTOR = 2.0
SI_HOLD_FACTOR = 0.0
SI_MAX_PATHS = 20
# every failing endpoint is listed (one path each), not just the shown
# 20, so a si_bound_waived endpoint can be told from an unwaived one
SI_LIST_PATHS = 100000
SI_PATH_RE = re.compile(
    rf"^{SI_PATH_MARK} (max|min) (\S+) (.+?) -> (.+?)\s*$", re.MULTILINE)
SI_SEVERITIES = ("warning", "error")
GATES_YAML = ENGINE / "reference" / "gates.yaml"


def si_bound_tcl(spef: Path) -> str:
    q = tcl_escape(str(spef))
    return (
        f'puts "{SI_BEGIN}"\n'
        "read_spef -max -keep_capacitive_coupling -coupling_reduction_factor "
        f"{SI_SETUP_FACTOR} {q}\n"
        "read_spef -min -keep_capacitive_coupling -coupling_reduction_factor "
        f"{SI_HOLD_FACTOR} {q}\n"
        + WORST_SLACK_TCL
        + "set sta_recovery_removal_checks_enabled 0\n"
        "foreach chipflow_si_side {max min} {\n"
        "    foreach chipflow_pe [find_timing_paths -path_delay "
        f"$chipflow_si_side -slack_max 0 -sort_by_slack "
        f"-group_path_count {SI_LIST_PATHS} "
        "-endpoint_path_count 1] {\n"
        f'        puts "{SI_PATH_MARK} $chipflow_si_side '
        "[get_property $chipflow_pe slack] "
        "[get_full_name [get_property $chipflow_pe startpoint]] -> "
        '[get_full_name [get_property $chipflow_pe endpoint]]"\n'
        "    }\n"
        "}\n"
        "set sta_recovery_removal_checks_enabled 1\n"
        f'puts "{SI_END}"\n')


def parse_si_bound(output: str) -> dict:
    """The crosstalk-bound section: worst setup/hold slack at the Miller
    factors and the failing paths, {"max": ws, "min": ws, "paths":
    {"max": [(slack, start, end)], "min": [...]}}."""
    head, sep, rest = output.partition(SI_BEGIN)
    body, end, _ = rest.partition(SI_END)
    if not sep or not end:
        raise CheckError(f"no {SI_BEGIN} ... {SI_END} section (the "
                         "crosstalk-bound pass did not finish)")
    slacks = {kind: float(val) for kind, val in SLACK_RE.findall(body)}
    if "max" not in slacks or "min" not in slacks:
        raise CheckError("the crosstalk-bound pass printed no parseable "
                         "worst-slack line")
    paths = {"max": [], "min": []}
    for side, slack, start, endp in SI_PATH_RE.findall(body):
        paths[side].append((float(slack), start, endp))
    return {"max": slacks["max"], "min": slacks["min"], "paths": paths}


def si_bound_severity(gates_path: Path | None = None) -> str:
    """gates.yaml's timing row `si_bound`: the severity of a negative
    crosstalk bound (default warning). Always the engine's own gates.yaml
    (statelib reads strengths from it the same way): a `gate.py --gates`
    file of another path does not reach this check."""
    return _timing_row_severity("si_bound", gates_path)


def pex_xcheck_severity(gates_path: Path | None = None) -> str:
    """gates.yaml's timing row `pex_xcheck`: the severity of a
    `pex_mismatch` between OpenRCX and magic on the critical nets
    (error in the engine's gates.yaml since #395; warning when the
    row names none)."""
    return _timing_row_severity("pex_xcheck", gates_path)


def _timing_row_severity(key: str, gates_path: Path | None) -> str:
    path = gates_path or GATES_YAML
    data = yamlio.safe_load(path.read_text(encoding="utf-8")) or {}
    for table in (data.get("gates") or {}).values():
        for row in (table or {}).values():
            if isinstance(row, dict) and row.get("tool") == "timing":
                sev = row.get(key, "warning")
                if sev not in SI_SEVERITIES:
                    raise CheckError(
                        f"{path.name}: timing row's {key} is {sev!r}, "
                        f"not one of {', '.join(SI_SEVERITIES)}")
                return sev
    return "warning"
# OpenSTA 3.1.0's `report_check_types -violators` prints a bare section
# header ("max slew", "max capacitance", "max fanout"), a column header and
# a dashed rule, then one row per violating pin ending "(VIOLATED)" - never
# the word "violation" (tests/fixtures/opensta/check_types_violators.txt is
# its real output). The rows are only the finding's detail: the pass/fail
# decision rests on sta's own per-check counters (the same ones LibreLane's
# corner.tcl reads), printed on one marker line the gate insists on seeing.
CHECK_KINDS = {"max slew": "slew", "max capacitance": "cap",
               "max fanout": "fanout"}
COUNTS_MARK = "chipflow_violation_counts"
COUNTS_RE = re.compile(
    rf"^{COUNTS_MARK} slew (\d+) cap (\d+) fanout (\d+)\s*$", re.MULTILINE)
VIOLATED_ROW_RE = re.compile(r"^(\S+)\s.*\(VIOLATED\)\s*$")
COUNTS_TCL = (f'puts "{COUNTS_MARK} slew [sta::max_slew_violation_count] '
              "cap [sta::max_capacitance_violation_count] "
              'fanout [sta::max_fanout_violation_count]"\n')


# check_setup and the signoff check types, each between marker lines so a
# run that died half-way is a refusal, never a clean section.
SETUP_BEGIN = "chipflow_check_setup_begin"
SECTION_MARK = "chipflow_section"
SIGNOFF_SECTIONS = ("min_pulse_width", "min_period", "clock_gating_setup",
                    "clock_gating_hold", "recovery", "removal")
# recovery/removal (#195) are path checks: -verbose prints each violating
# path's "Endpoint: <pin> (recovery check ...)" line, the plain form only a
# per-group slack.
ASYNC_SECTIONS = ("recovery", "removal")
SIGNOFF_END = f"{SECTION_MARK} end"
SIGNOFF_TCL = (
    f'puts "{SETUP_BEGIN}"\n'
    "check_setup -verbose -unconstrained_endpoints -multiple_clock "
    "-no_clock -loops -generated_clocks\n"
    + "".join(f'puts "{SECTION_MARK} {name}"\n'
              f"report_check_types -{name} -violators"
              f"{' -verbose' if name in ASYNC_SECTIONS else ''}\n"
              for name in SIGNOFF_SECTIONS)
    + f'puts "{SIGNOFF_END}"\n')
# #555: every register async pin that has a constrained (recovery) path at
# all, slack aside. OpenSTA's check_setup does not list a flop's async
# set/reset pin as an unconstrained endpoint even when only an unconstrained
# path reaches it (a reset input with no set_input_delay, or a
# set_false_path on it), so its release goes untimed with no finding;
# async_release_violations() compares this list with the netlist's pins.
# Recovery checks are on here (SIGNOFF_TCL ran with them on).
ASYNC_TIMED_BEGIN = "chipflow_async_timed_begin"
ASYNC_TIMED_END = "chipflow_async_timed_end"
ASYNC_TIMED_MARK = "chipflow_async_timed"
ASYNC_TIMED_TCL = (
    f'puts "{ASYNC_TIMED_BEGIN}"\n'
    "set cf_async [all_registers -async_pins]\n"
    "if {[llength $cf_async]} {\n"
    "  foreach cf_pe [find_timing_paths -to $cf_async -path_delay max "
    "-group_path_count 1000000 -endpoint_path_count 1] {\n"
    f'    puts "{ASYNC_TIMED_MARK} '
    '[get_full_name [get_property $cf_pe endpoint]]"\n'
    "  }\n"
    "}\n"
    f'puts "{ASYNC_TIMED_END}"\n')


def parse_async_timed(output: str) -> set[str] | None:
    """The async pins ASYNC_TIMED_TCL found a constrained path to, or None
    when the section is missing or cut short (async_release_violations()
    refuses that if the netlist has any pin to judge)."""
    _, sep, rest = output.partition(ASYNC_TIMED_BEGIN)
    body, end, _ = rest.partition(ASYNC_TIMED_END)
    if not sep or not end:
        return None
    return {_inst_name(line.split(None, 1)[1].strip())
            for line in body.splitlines()
            if line.startswith(ASYNC_TIMED_MARK + " ")}


# #145: read_current_sdc's (scripts/openroad/common/io.tcl) propagation
# fallback, run after read_sdc as LibreLane runs it: an SDC that never says
# set_propagated_clock/unset_propagated_clock gets every clock propagated
# (OPENLANE_SDC_IDEAL_CLOCKS=0), so a hand-written signoff SDC with no
# propagation line is timed with skew here too, not ideal. Then every clock
# still ideal after it - signoff is post-CTS, so an ideal clock hides skew
# and insertion delay, the main hold risk - is listed between markers, as
# corner.tcl's unpropagated.rpt lists them. A clock with no source (a
# virtual IO clock) is ideal on purpose and is not listed.
# One difference from io.tcl: the fallback leaves a generated clock with no
# master (period still 0 after update_generated_clks; check_setup's
# generated_clock_unreachable) ideal, since OpenSTA 3.1.0 segfaults in
# report_worst_slack on it once propagated. It is still an error either
# way: check_setup reports it, and it is listed here.
IDEAL_BEGIN = "chipflow_ideal_clocks_begin"
IDEAL_MARK = "chipflow_ideal_clock"
IDEAL_END = "chipflow_ideal_clocks_end"


def propagation_tcl(sdc: Path) -> str:
    q = tcl_escape(str(sdc))
    return (
        "proc chipflow_string_in_file {file_path substring} {\n"
        "    set f [open $file_path r]\n"
        "    set data [read $f]\n"
        "    close $f\n"
        "    return [expr {[string first $substring $data] != -1}]\n"
        "}\n"
        f"if {{ ![chipflow_string_in_file {q} \"set_propagated_clock\"] && "
        f"![chipflow_string_in_file {q} \"unset_propagated_clock\"] }} {{\n"
        "    if { [info exists ::env(OPENLANE_SDC_IDEAL_CLOCKS)] && "
        "$::env(OPENLANE_SDC_IDEAL_CLOCKS) } {\n"
        "        unset_propagated_clock [all_clocks]\n"
        "    } else {\n"
        "        sta::update_generated_clks\n"
        "        foreach chipflow_clk [all_clocks] {\n"
        "            if { ![get_property $chipflow_clk is_generated] || "
        "[get_property $chipflow_clk period] > 0 } {\n"
        "                set_propagated_clock $chipflow_clk\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "}\n")


IDEAL_TCL = (
    f'puts "{IDEAL_BEGIN}"\n'
    "foreach chipflow_clk [all_clocks] {\n"
    "    if { ![get_property $chipflow_clk is_propagated] && "
    "[llength [get_property $chipflow_clk sources]] > 0 } {\n"
    f'        puts "{IDEAL_MARK} [get_property $chipflow_clk full_name]"\n'
    "    }\n"
    "}\n"
    f'puts "{IDEAL_END}"\n')


def parse_ideal_clocks(output: str) -> list[str]:
    """The clocks IDEAL_TCL listed as ideal after CTS. No closing marker is
    a CheckError: a run that died before it proves no clock propagated."""
    lines = [ln.strip() for ln in output.splitlines()]
    if IDEAL_BEGIN not in lines or IDEAL_END not in lines:
        raise CheckError(f"eda sta printed no {IDEAL_BEGIN}/{IDEAL_END} "
                         "lines - the ideal clock check never ran")
    start, end = lines.index(IDEAL_BEGIN), lines.index(IDEAL_END)
    return [ln[len(IDEAL_MARK) + 1:].strip() for ln in lines[start + 1:end]
            if ln.startswith(IDEAL_MARK + " ")]


UNCERTAINTY_BEGIN = "chipflow_clock_uncertainty_begin"
UNCERTAINTY_CLOCK = "chipflow_clock"
UNCERTAINTY_END = "chipflow_clock_uncertainty_end"


def uncertainty_tcl(applied_sdc: Path) -> str:
    """Every clock's name, then the set_clock_uncertainty lines of the
    constraints as OpenSTA holds them after the SDC is read (#73). OpenSTA
    3.1.0 has no Tcl getter for a clock's uncertainty, and write_sdc is
    how it says it: one `set_clock_uncertainty [-setup|-hold] V CLOCK`
    line per clock that carries one (a later set overrides an earlier)."""
    path = tcl_escape(str(applied_sdc))
    return (f"write_sdc -no_timestamp {path}\n"
            f'puts "{UNCERTAINTY_BEGIN}"\n'
            "foreach chipflow_clk [all_clocks] {\n"
            f'    puts "{UNCERTAINTY_CLOCK} [get_property $chipflow_clk full_name]"\n'
            "}\n"
            f"set chipflow_fh [open {path} r]\n"
            "foreach chipflow_line [split [read $chipflow_fh] \"\\n\"] {\n"
            "    if {[string match {set_clock_uncertainty *} $chipflow_line]} {\n"
            "        puts $chipflow_line\n"
            "    }\n"
            "}\n"
            "close $chipflow_fh\n"
            f'puts "{UNCERTAINTY_END}"\n')


_UNC_OBJ = re.compile(r"\[get_(clocks|pins|ports)\s+(\{[^}]*\}|[^\]]+)\]")
_UNC_FROM = ("-from", "-rise_from", "-fall_from")
_UNC_TO = ("-to", "-rise_to", "-fall_to")


def _sdc_name(word: str) -> str:
    """One SDC object name as write_sdc prints it: braces off. OpenSTA
    3.1.0 prints a clock's own name raw (v[0], not v\\[0\\])."""
    word = word.strip()
    if word.startswith("{") and word.endswith("}"):
        return word[1:-1]
    return word


def parse_clock_uncertainty(output: str) -> tuple[dict[str, float | None],
                                                  list[tuple[str, float]],
                                                  list[str]]:
    """({clock: setup uncertainty ns, None when none applies}, [(pin or
    port, setup uncertainty ns)], [clocks whose figure is a -from/-to
    line's]) from uncertainty_tcl's section.

    OpenSTA lets an inter-clock value (-from/-to) and a pin's value take
    precedence over a clock's own, so a clock's figure here is the lowest
    of its own value and every inter-clock setup value that names it
    (conservative: a path between two clocks is held to the smaller
    budget too). Hold-only lines do not count. No closing marker is a
    CheckError."""
    lines = [ln.strip() for ln in output.splitlines()]
    if UNCERTAINTY_BEGIN not in lines or UNCERTAINTY_END not in lines:
        raise CheckError(f"eda sta printed no {UNCERTAINTY_BEGIN}/"
                         f"{UNCERTAINTY_END} lines - the clock uncertainty "
                         "read-back never ran")
    start, end = lines.index(UNCERTAINTY_BEGIN), lines.index(UNCERTAINTY_END)
    own: dict[str, float | None] = {}
    inter: dict[str, list[float]] = {}
    pins: list[tuple[str, float]] = []
    for ln in lines[start + 1:end]:
        if ln.startswith(UNCERTAINTY_CLOCK + " "):
            own.setdefault(ln[len(UNCERTAINTY_CLOCK) + 1:].strip(), None)
            continue
        if not ln.startswith("set_clock_uncertainty "):
            continue
        objs = []   # (flag before it, kind, [names])
        rest = ln[len("set_clock_uncertainty "):]
        for m in _UNC_OBJ.finditer(rest):
            before = rest[:m.start()].split()
            flag = before[-1] if before and before[-1].startswith("-") else None
            names = [_sdc_name(w) for w in
                     (m.group(2)[1:-1].split() if m.group(2).startswith("{")
                      else m.group(2).split())]
            objs.append((flag, m.group(1), names))
        words = _UNC_OBJ.sub(" ", rest).split()
        words = [w for w in words if w not in _UNC_FROM + _UNC_TO]
        side = "both"
        for flag in ("-setup", "-hold"):
            if flag in words:
                side = flag[1:]
                words.remove(flag)
        if side == "hold":
            continue
        value = None
        for i, w in enumerate(words):
            try:
                value = float(w)
            except ValueError:
                continue
            words = words[:i] + words[i + 1:]
            break
        if value is None:
            continue
        if any(f in _UNC_FROM + _UNC_TO for f, _, _ in objs):
            for f, kind, names in objs:
                if kind == "clocks":
                    for n in names:
                        inter.setdefault(n, []).append(value)
        elif objs:
            for _, kind, names in objs:
                if kind == "clocks":
                    for n in names:
                        if n in own:
                            own[n] = value
                else:
                    pins.extend((n, value) for n in names)
        elif words:
            name = _sdc_name(" ".join(words))   # a name may hold a space
            if name in own:
                own[name] = value
    clocks: dict[str, float | None] = {}
    via_inter = []
    for name, v in own.items():
        vals = ([v] if v is not None else []) + inter.get(name, [])
        if inter.get(name) and v is None:
            vals.append(0.0)    # paths inside it the -from/-to misses
        clocks[name] = min(vals) if vals else None
        if inter.get(name) and clocks[name] in inter[name] + [0.0]:
            via_inter.append(name)
    return clocks, pins, sorted(via_inter)


def _below(have: float, need: float) -> bool:
    # write_sdc prints four decimals; the need rounds up, never down
    return round(have, 4) < math.ceil(need * 1e4 - 1e-9) / 1e4


def uncertainty_violations(applied: dict, budgets: dict, top: str,
                           corner: str, pins=(), via_inter=()) -> list[dict]:
    """clock_uncertainty_below_budget for each clock whose setup
    uncertainty is under its declared jitter budget (a clock with none
    applied counts 0) and, when any budget is declared, for each pin or
    port whose own uncertainty (which OpenSTA lets override the clock's)
    is under the largest one; clock_jitter_unknown_clock for a budget on a
    clock the SDC never creates."""
    out = []
    for name, b in sorted(budgets.items()):
        if name not in applied:
            out.append(checklib.violation(
                "timing", "error", None, top, "clock_jitter_unknown_clock",
                [name], f"corner {corner}: spec.yaml clock.jitter names "
                f"clock {name!r}, which the signoff SDC never creates "
                f"(clocks: {', '.join(sorted(applied)) or 'none'}) - a "
                "budget on no clock is checked against nothing",
                "opensta", corner=corner))
            continue
        have = applied[name] or 0.0
        need = b.required_ns
        if _below(have, need):
            out.append(checklib.violation(
                "timing", "error", None, top, "clock_uncertainty_below_budget",
                [name], f"corner {corner}: clock {name} has setup "
                f"uncertainty {have:.4f} ns (the lowest of its own and any "
                f"-from/-to value naming it), under the {need:.4f} ns its "
                f"declared jitter needs ({b.ps_rms:g} ps rms x {b.sigma:g} "
                f"sigma over {b.cycles} {b.accumulation} cycle(s)) - "
                + (f"raise or drop the set_clock_uncertainty -from/-to line "
                   f"naming {name} (it takes precedence over the clock's "
                   "own value)" if name in via_inter else
                   f"set set_clock_uncertainty -setup {need:.4f} on it after "
                   "base.sdc's (CLOCK_UNCERTAINTY_CONSTRAINT)")
                + ", or lower the budget with evidence", "opensta",
                corner=corner))
    if budgets:
        need = max(b.required_ns for b in budgets.values())
        for pin, have in sorted(pins):
            if _below(have, need):
                out.append(checklib.violation(
                    "timing", "error", None, top,
                    "clock_uncertainty_below_budget", [pin],
                    f"corner {corner}: pin/port {pin} carries its own setup "
                    f"uncertainty {have:.4f} ns, under the {need:.4f} ns the "
                    "largest declared jitter budget needs; on a clock pin "
                    "OpenSTA uses it in place of the clock's (the gate does "
                    "not trace which clock reaches the pin, so any pin "
                    "value is held to the largest budget) - drop that "
                    "set_clock_uncertainty or raise it", "opensta",
                    corner=corner))
    return out


# OpenSTA folds recovery checks into `report_worst_slack -max` and removal
# into `-min`, so with them on a late reset release reads as a setup
# violation. The worst-slack lines are taken with them off (setup/hold
# only) and they are named in their own sections instead.
# An SDC may set its own command units (set_cmd_units -time ps); the
# slack lines and write_sdc print in them, and both are read as ns.
UNITS_TCL = "set_cmd_units -time ns\n"
WORST_SLACK_TCL = ("set sta_recovery_removal_checks_enabled 0\n"
                   "report_worst_slack -max\n"
                   "report_worst_slack -min\n"
                   "set sta_recovery_removal_checks_enabled 1\n")
# Per-clock worst slack (#497): for each SDC clock, the worst setup and
# hold slack over the paths it captures (find_timing_paths -to the clock;
# path groups are per capture clock), with recovery/removal off as above.
# A clock that captures no path prints INF.
CLOCK_SLACK_BEGIN = "chipflow_clock_slack_begin"
CLOCK_SLACK_END = "chipflow_clock_slack_end"
CLOCK_SLACK_MARK = "chipflow_clock_slack"
CLOCK_SLACK_TCL = (
    f'puts "{CLOCK_SLACK_BEGIN}"\n'
    "set sta_recovery_removal_checks_enabled 0\n"
    "foreach cf_clk [all_clocks] {\n"
    "  set cf_name [get_name $cf_clk]\n"
    "  foreach cf_side {max min} {\n"
    "    set cf_ws INF\n"
    "    foreach cf_pe [find_timing_paths -path_delay $cf_side -to $cf_clk "
    "-group_path_count 1 -endpoint_path_count 1 -sort_by_slack] {\n"
    "      set cf_s [get_property $cf_pe slack]\n"
    '      if {$cf_ws eq "INF" || $cf_s < $cf_ws} { set cf_ws $cf_s }\n'
    "    }\n"
    f'    puts "{CLOCK_SLACK_MARK} $cf_side $cf_ws {{$cf_name}}"\n'
    "  }\n"
    "}\n"
    "set sta_recovery_removal_checks_enabled 1\n"
    f'puts "{CLOCK_SLACK_END}"\n')
CLOCK_SLACK_RE = re.compile(
    rf"^{CLOCK_SLACK_MARK} (max|min) (\S+) \{{(.*)\}}\s*$", re.M)
# OpenSTA's CheckTiming.cc: "Warning: There %is %d <what>%s." then one
# indented line per item (a loop's listing also carries "| loop cut point"
# and a dashed rule, which are not items).
SETUP_HEAD_RE = re.compile(r"^Warning: There (?:is|are) (\d+) (.+?)\.?\s*$")
SETUP_KINDS = (("unclocked", "unclocked_register"),
               ("unconstrained endpoint", "unconstrained_endpoint"),
               ("multiple clock", "multiple_clock"),
               ("combinational loop", "combinational_loop"),
               ("generated clock", "generated_clock_unreachable"))
# min pulse width / min period rows: "f0/CLK (high)  0.71 0.30 -0.41 (VIOLATED)"
CHECK_ROW_RE = re.compile(r"^(\S+(?: \((?:high|low)\))?)\s.*\(VIOLATED\)\s*$")
# clock gating rows are per path group: "gated clock   -0.50"
GROUP_ROW_RE = re.compile(r"^(.*\S)\s+(-?[0-9.]+(?:e-?[0-9]+)?)\s*$")
# recovery/removal -verbose paths: "Endpoint: _093_ (recovery check against
# rising-edge clock clk)" ... "-2.24   slack (VIOLATED)"
ENDPOINT_RE = re.compile(r"^Endpoint: (\S+) \((?:recovery|removal) check\b")
PATH_SLACK_RE = re.compile(r"^(-?[0-9.]+(?:e-?[0-9]+)?)\s+slack \(VIOLATED\)")


def parse_check_setup(output: str) -> dict:
    """{kind: [items]} from check_setup's warnings between SETUP_BEGIN and
    the first signoff section marker. A run that never printed SETUP_BEGIN
    is a CheckError. An unknown "There is N ..." heading is kept under its
    own text so a new OpenSTA message is never silently dropped."""
    lines = output.splitlines()
    try:
        start = lines.index(SETUP_BEGIN)
    except ValueError:
        raise CheckError(f"eda sta printed no {SETUP_BEGIN} line - "
                         "check_setup never ran") from None
    found: dict[str, list[str]] = {}
    current = None
    for line in lines[start + 1:]:
        if line.startswith(SECTION_MARK):
            break
        head = SETUP_HEAD_RE.match(line)
        if head:
            what = head.group(2)
            current = next((k for key, k in SETUP_KINDS if key in what),
                           what)
            found.setdefault(current, [])
            continue
        if current and line[:1].isspace():
            item = line.strip()
            if item and item[0] not in "|-" and item not in found[current]:
                found[current].append(item)
            continue
        current = None
    return found


def parse_signoff_checks(output: str) -> dict:
    """{section: [violating pin or group, ...]} for SIGNOFF_SECTIONS. No
    closing SIGNOFF_END marker (or a section's own marker missing) is a
    CheckError: a run that died part-way proves nothing clean."""
    lines = output.splitlines()
    if SIGNOFF_END not in lines:
        raise CheckError(f"eda sta printed no {SIGNOFF_END!r} line - the "
                         "min pulse width/min period/clock gating/"
                         "recovery/removal checks never finished")
    result: dict[str, list[str]] = {}
    current = None
    pending = None
    for line in lines:
        if line.startswith(SECTION_MARK + " "):
            pending = None
            current = line[len(SECTION_MARK) + 1:].strip()
            if current in SIGNOFF_SECTIONS:
                result[current] = []
            else:
                current = None
            continue
        if current is None:
            continue
        stripped = line.strip()
        if current in ASYNC_SECTIONS:
            endpoint = ENDPOINT_RE.match(stripped)
            if endpoint:
                pending = endpoint.group(1)
            slack = PATH_SLACK_RE.match(stripped)
            if slack and pending:
                result[current].append(f"{pending} (slack {slack.group(1)})")
                pending = None
        elif current.startswith("clock_gating"):
            row = GROUP_ROW_RE.match(stripped)
            if row and not stripped.startswith(("Group", "-")):
                if float(row.group(2)) < 0:
                    result[current].append(
                        f"{row.group(1)} (slack {row.group(2)})")
        else:
            row = CHECK_ROW_RE.match(stripped)
            if row:
                result[current].append(row.group(1))
    missing = [s for s in SIGNOFF_SECTIONS if s not in result]
    if missing:
        raise CheckError(f"eda sta printed no {SECTION_MARK} marker for "
                         f"{missing} - those checks never ran")
    return result


def parse_clock_slack(output: str) -> dict:
    """{clock: {"setup_ws": ns, "hold_ws": ns}} from CLOCK_SLACK_TCL's
    section (INF when the clock captures no path). No whole section, or a
    clock with one side missing, is a CheckError: a per-clock floor is
    never held to a number that was not read."""
    _, sep, rest = output.partition(CLOCK_SLACK_BEGIN)
    body, end, _ = rest.partition(CLOCK_SLACK_END)
    if not sep or not end:
        raise CheckError(f"eda sta printed no {CLOCK_SLACK_BEGIN} ... "
                         f"{CLOCK_SLACK_END} section - the per-clock worst "
                         "slack never finished")
    clocks: dict[str, dict] = {}
    for side, val, name in CLOCK_SLACK_RE.findall(body):
        key = "setup_ws" if side == "max" else "hold_ws"
        try:
            clocks.setdefault(name, {})[key] = float(val)
        except ValueError:
            raise CheckError(f"clock {name!r}: unparseable {side} slack "
                             f"{val!r}") from None
    half = sorted(n for n, c in clocks.items() if len(c) != 2)
    if half:
        raise CheckError(f"the per-clock worst slack names clock(s) {half} "
                         "on one side only")
    return clocks


def parse_check_types(output: str) -> dict:
    """{"slew"|"cap"|"fanout": {"count": n, "pins": [...]}} from one sta
    run's output. `count` is sta's own counter; `pins` the "(VIOLATED)"
    rows listed under that check's section header. No counts line at all
    is a CheckError: a run that never reached it proves nothing clean."""
    m = COUNTS_RE.search(output)
    if not m:
        raise CheckError(f"eda sta printed no {COUNTS_MARK} line - the "
                         "slew/cap/fanout check never ran")
    result = {kind: {"count": int(n), "pins": []}
              for kind, n in zip(("slew", "cap", "fanout"), m.groups())}
    current = None
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.lower() in CHECK_KINDS:
            current = CHECK_KINDS[stripped.lower()]
            continue
        row = VIOLATED_ROW_RE.match(stripped)
        if row and current:
            result[current]["pins"].append(row.group(1))
    return result


def _pdk_root() -> Path:
    proc = subprocess.run([str(EDA_BIN), "--print-toolchain-root"],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace")
    if proc.returncode != 0 or not proc.stdout.strip():
        raise CheckError(f"eda --print-toolchain-root failed: "
                         f"{proc.stderr.strip()}")
    return Path(proc.stdout.strip()) / "foss" / "pdks"


# LibreLane's common/tcl.py: what Tcl reads as one word unquoted.
_TCL_UNSAFE = re.compile(r"[^\w@%+=:,./-]", re.ASCII).search
_TCL_IN_QUOTES = re.compile(r"([\\$\"\[])")
_ENV_KEY = re.compile(r"^\w+$", re.ASCII)
# read_current_sdc's (scripts/openroad/common/io.tcl) compatibility layer
# for deprecated names a user SDC may still read.
COMPAT_TCL = """\
set ::env(IO_PCT) [expr $::env(IO_DELAY_CONSTRAINT) / 100.0]
set ::env(SYNTH_TIMING_DERATE) [expr $::env(TIME_DERATING_CONSTRAINT) / 100.0]
set ::env(SYNTH_MAX_FANOUT) $::env(MAX_FANOUT_CONSTRAINT)
set ::env(SYNTH_CLOCK_UNCERTAINTY) $::env(CLOCK_UNCERTAINTY_CONSTRAINT)
set ::env(SYNTH_CLOCK_TRANSITION) $::env(CLOCK_TRANSITION_CONSTRAINT)
set ::env(SYNTH_CAP_LOAD) $::env(OUTPUT_CAP_LOAD)
if { [info exists ::env(MAX_TRANSITION_CONSTRAINT)] } {
    set ::env(SYNTH_MAX_TRAN) $::env(MAX_TRANSITION_CONSTRAINT)
}
"""


def tcl_escape(s: str) -> str:
    """LibreLane's TclUtils.escape: `s` verbatim when Tcl reads it as one
    word, else double-quoted with $ [ " \\ escaped."""
    if s == "":
        return '""'
    if not _TCL_UNSAFE(s):
        return s
    return '"' + _TCL_IN_QUOTES.sub(r"\\\1", s).replace("\n", r"\n") + '"'


def value_to_tcl(value) -> str:
    """LibreLane's TclStep.value_to_tcl on a value as resolved.json holds
    it: a dict or list joined as a Tcl list, a bool 1/0, else str()."""
    if isinstance(value, dict):
        return " ".join(tcl_escape(value_to_tcl(x))
                        for kv in value.items() for x in kv)
    if isinstance(value, list):
        return " ".join(tcl_escape(value_to_tcl(x)) for x in value)
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def _scripts_dir(pdk_root: Path) -> Path:
    """LibreLane's scripts/ in the toolchain tree (pdk_root is
    <tree>/foss/pdks): what SCRIPTS_DIR names in its own steps."""
    tree = pdk_root.parent.parent
    found = sorted(tree.glob(
        "usr/local/lib/python3*/dist-packages/librelane/scripts"))
    if not found:
        raise CheckError(f"no librelane/scripts under {tree} - the toolchain "
                         "tree has no LibreLane to read base.sdc from")
    return found[-1]


def resolved_config(ws: Path, run_dir: Path) -> dict:
    """The harden run's resolved.json, every path under its DESIGN_DIR
    read from this workspace's harden/ instead."""
    resolved = run_dir / "resolved.json"
    try:
        config = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CheckError(f"cannot read the harden run's config {resolved} "
                         f"({exc}) - re-run the harden gate") from exc
    config.pop("meta", None)
    harden_dir = ws / "harden"
    design_dir = str(config.get("DESIGN_DIR") or "").rstrip("/")

    def rebase(v):
        if isinstance(v, list):
            return [rebase(x) for x in v]
        if isinstance(v, dict):
            return {k: rebase(x) for k, x in v.items()}
        if (isinstance(v, str) and design_dir
                and (v == design_dir or v.startswith(design_dir + "/"))):
            return str(harden_dir) + v[len(design_dir):]
        return v

    config = {k: rebase(v) for k, v in config.items()}
    config["DESIGN_DIR"] = str(harden_dir)
    return config


def signoff_sdc(ws: Path, run_dir: Path, pdk_root: Path) -> tuple[Path, str]:
    """The SDC LibreLane's signoff STA read and the Tcl that sets up the
    ::env it read it under (everything but the corner's own name)."""
    config = resolved_config(ws, run_dir)
    scripts = _scripts_dir(pdk_root)
    sdc = (config.get("SIGNOFF_SDC_FILE") or config.get("PNR_SDC_FILE")
           or config.get("FALLBACK_SDC") or str(scripts / "base.sdc"))
    sdc = Path(sdc)
    if not sdc.is_file():
        # a FALLBACK_SDC recorded from another toolchain tree: the same
        # base.sdc in this one.
        if sdc.name == "base.sdc" and (scripts / "base.sdc").is_file():
            sdc = scripts / "base.sdc"
        else:
            raise CheckError(f"the harden run's signoff SDC {sdc} does not "
                             "exist - re-run the harden gate")
    lines = [f"set ::env({k}) {tcl_escape(value_to_tcl(v))}"
             for k, v in config.items()
             if v is not None and _ENV_KEY.match(k)]
    lines += [f"set ::env(SCRIPTS_DIR) {tcl_escape(str(scripts))}",
              f"set ::env(_SDC_IN) {tcl_escape(str(sdc))}",
              "set ::env(OPENLANE_SDC_IDEAL_CLOCKS) 0"]
    return sdc, "\n".join(lines) + "\n" + COMPAT_TCL


def run_corner(final_dir: Path, top: str, corner: str, pdk_root: Path,
              work_dir: Path, sdc: Path, env_tcl: str,
              critical: bool = False) -> dict:
    bucket = corner.split("_", 1)[0]
    lib = ttlib.stdcell_liberty_path(corner, pdk_root)
    netlist = final_dir / "nl" / f"{top}.nl.v"
    spef = final_dir / "spef" / bucket / f"{top}.{bucket}.spef"
    for label, p in (("liberty", lib), ("netlist", netlist), ("sdc", sdc),
                     ("spef", spef)):
        if not p.is_file():
            raise CheckError(f"corner {corner!r}: no {label} at {p}")

    # written under work_dir (log/timing_work/), never final_dir: final_dir
    # sits inside harden/, the exact directory tree the "harden" artifact
    # kind hashes for freshness (invalidation.yaml) - a scratch file dropped
    # there would change that hash on every timing run and falsely stale
    # every OTHER gate that also reads "harden" (drc, lvs, glsim, precheck,
    # release), including timing's own last-recorded pass.
    tcl = work_dir / f".sta_{corner}.tcl"
    tcl.write_text(
        f"read_liberty {lib}\n"
        f"read_verilog {netlist}\n"
        f"link_design {top}\n"
        + env_tcl
        + f"set ::env(_CURRENT_CORNER_NAME) {tcl_escape(corner)}\n"
        f"read_sdc {tcl_escape(str(sdc))}\n"
        + propagation_tcl(sdc)
        + f"read_spef {spef}\n"
        + IDEAL_TCL
        + UNITS_TCL
        + WORST_SLACK_TCL
        + CLOCK_SLACK_TCL
        + "report_check_types -max_slew -max_capacitance -max_fanout -violators\n"
        + COUNTS_TCL + SIGNOFF_TCL + ASYNC_TIMED_TCL
        + uncertainty_tcl(work_dir / f".sta_{corner}.applied.sdc")
        + (pexlib.critical_paths_tcl() if critical else "")
        + si_bound_tcl(spef)
        + "exit\n", encoding="utf-8")
    try:
        proc = checklib.run_tool([str(EDA_BIN), "sta", str(tcl)],
                                 stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, encoding="utf-8", errors="replace",
                                 wall=TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise CheckError(f"corner {corner!r}: eda sta "
                         f"{checklib.timeout_why(exc)}: {exc}") from exc
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    plain = output.partition(SI_BEGIN)[0]
    slacks = {kind: float(val) for kind, val in SLACK_RE.findall(plain)}
    if "max" not in slacks or "min" not in slacks:
        raise CheckError(
            f"corner {corner!r}: eda sta produced no parseable worst-slack "
            f"line (exit {proc.returncode}): {output[-2000:]}")
    try:
        checks = parse_check_types(output)
    except CheckError as exc:
        raise CheckError(f"corner {corner!r}: {exc} (exit {proc.returncode}): "
                         f"{output[-2000:]}") from exc
    try:
        setup_findings = parse_check_setup(output)
        clocks = parse_clock_slack(plain)
        signoff = parse_signoff_checks(output)
        ideal = parse_ideal_clocks(output)
        uncertainty, pin_uncertainty, via_inter = parse_clock_uncertainty(output)
        si = parse_si_bound(output)
        async_timed = parse_async_timed(output)
        crit = pexlib.parse_critical_paths(output) if critical else None
    except pexlib.PexError as exc:
        raise CheckError(f"corner {corner!r}: {exc} (exit {proc.returncode}): "
                         f"{output[-2000:]}") from exc
    except CheckError as exc:
        raise CheckError(f"corner {corner!r}: {exc} (exit {proc.returncode}): "
                         f"{output[-2000:]}") from exc
    violators = []
    for kind, found in checks.items():
        if found["count"] or found["pins"]:
            pins = found["pins"]
            shown = ", ".join(pins[:5]) + (" ..." if len(pins) > 5 else "")
            violators.append(f"max {kind}: {max(found['count'], len(pins))} "
                             f"violating pin(s){': ' + shown if shown else ''}")
    return {"corner": corner, "setup_ws": slacks["max"], "hold_ws": slacks["min"],
           "clocks": clocks,
           "violators": violators, "check_setup": setup_findings,
           "async_timed": async_timed,
           "signoff": signoff, "ideal_clocks": ideal,
           "clock_uncertainty": uncertainty,
           "pin_uncertainty": pin_uncertainty,
           "uncertainty_via_inter": via_inter,
           "si_setup_ws": si["max"], "si_hold_ws": si["min"],
           "si_paths": si["paths"], "critical_paths": crit}


SIGNOFF_KINDS = {"min_pulse_width": "min_pulse_width_violation",
                 "min_period": "min_period_violation",
                 "clock_gating_setup": "clock_gating_violation",
                 "clock_gating_hold": "clock_gating_violation",
                 "recovery": "recovery_violation",
                 "removal": "removal_violation"}
SETUP_WHY = {
    "unclocked_register": "register/latch clock pin(s) no clock reaches - "
        "a divided or gated clock with no create_generated_clock",
    "unconstrained_endpoint": "endpoint(s) with no timing check or IO "
        "delay - list intended ones in spec.yaml timing.unconstrained_ok",
    "generated_clock_unreachable": "generated clock(s) with no path to "
        "their master clock - the SDC keys them on a pin that no longer "
        "connects to the source",
    "combinational_loop": "combinational loop(s); OpenSTA cuts them, so "
        "the paths through them are not timed",
}


def _finite(x):
    return None if x is None or math.isinf(x) else x


def _shown(items: list[str]) -> str:
    return ", ".join(items[:5]) + (" ..." if len(items) > 5 else "")


def unconstrained_waivers(spec: dict) -> list[str]:
    """spec.yaml `timing.unconstrained_ok`: pin/port name globs whose
    unconstrained endpoints are intended (TT's `ena`, a test-only pin)."""
    timing = spec.get("timing") or {}
    waived = timing.get("unconstrained_ok") if isinstance(timing, dict) else None
    if waived is None:
        return []
    if (not isinstance(waived, list)
            or not all(isinstance(w, str) and w for w in waived)):
        raise CheckError("spec.yaml timing.unconstrained_ok must be a list "
                         "of pin/port names")
    return waived


def _waiver_of(endpoint: str, waived: list[str]) -> str | None:
    return next((w for w in waived if fnmatch.fnmatchcase(endpoint, w)),
                None)


def _inst_name(name: str) -> str:
    """OpenSTA and yosys spell an escaped instance name differently
    (`a\\[0\\]` against `a[0]`); compare them without the escapes."""
    return name.replace("\\", "")


LIB_TIE = re.compile(r"__tie[hl]$")


def async_release_pins(final_dir: Path, top: str, liberty: Path,
                       work_dir: Path) -> set[str]:
    """#555: "inst/PIN" for every async set/reset pin (cdclib.RESET_PINS)
    of a flop in the routed netlist that must have its release timed: not a
    latch, not a reset synchroniser stage (cdclib's chains - a stage's own
    reset is released asynchronously by design), and not tied to a
    constant or a tie cell."""
    netlist = final_dir / "nl" / f"{top}.nl.v"
    work_dir.mkdir(parents=True, exist_ok=True)
    out_json = work_dir / ".async_release.json"
    script = work_dir / ".async_release.ys"
    script.write_text(f"read_liberty -lib {liberty}\n"
                      f"read_verilog {netlist}\n"
                      f"hierarchy -top {top}\n"
                      f"write_json {out_json}\n", encoding="utf-8")
    why = f"reading {netlist.name} for its flops' async reset pins"
    try:
        proc = checklib.run_tool(
            [str(EDA_BIN), "yosys", "-q", "-s", str(script)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", wall=TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise CheckError(f"{why}: yosys {checklib.timeout_why(exc)}") \
            from exc
    if proc.returncode != 0 or not out_json.is_file():
        raise CheckError(
            f"{why}: yosys exited {proc.returncode}: "
            f"{((proc.stdout or '') + (proc.stderr or ''))[-2000:]}")
    module = (json.loads(out_json.read_text(encoding="utf-8"))
              .get("modules", {}).get(top))
    if module is None:
        raise CheckError(f"{why}: no module {top} in it")
    an = cdclib.Analysis(module)
    stages = {f.name for chain in an.sync_stages_of.values() for f in chain}
    nl = an.nl
    out = set()
    for ff in nl.flops.values():
        if ff.latch or ff.name in stages:
            continue
        conn = (module["cells"].get(ff.name)
                or module["cells"].get("\\" + ff.name) or {}) \
            .get("connections") or {}
        for pin in cdclib.RESET_PINS:
            bits = conn.get(pin)
            if not bits or bits[0] in cdclib.CONST:
                continue
            base, _ = nl.canon(bits[0])
            if base in cdclib.CONST or LIB_TIE.search(
                    nl.cells.get(base, ("", ""))[1]):
                continue
            out.add(f"{_inst_name(ff.name)}/{pin}")
    return out


def async_release_violations(r: dict, top: str, pins: set[str],
                             waived: list[str]) -> list[dict]:
    """#555: the pins async_release_pins() found that this corner's STA
    gave no constrained path - their release is never checked for recovery
    or removal. unconstrained_ok does not cover them."""
    if not pins:
        return []
    timed = r.get("async_timed")
    if timed is None:
        raise CheckError(f"corner {r['corner']}: eda sta printed no "
                         f"{ASYNC_TIMED_BEGIN} ... {ASYNC_TIMED_END} section "
                         "- the flops' async reset release was never checked")
    untimed = sorted(p for p in pins if p not in timed)
    if not untimed:
        return []
    shown = [p + (f" (unconstrained_ok {w!r} does not cover it)"
                  if (w := _waiver_of(p, waived)) else "")
             for p in untimed]
    return [checklib.violation(
        "timing", "error", None, top, "async_release_untimed", untimed[:50],
        f"corner {r['corner']}: {len(untimed)} async set/reset pin(s) of "
        "flops that are not reset synchroniser stages have no constrained "
        "path, so their reset release has no recovery/removal check: "
        + _shown(shown)
        + " - drive the reset from a reset synchroniser, or give the reset "
        "input a set_input_delay (and no set_false_path) so its release "
        "is timed", "opensta", corner=r["corner"])]


def signoff_violations(r: dict, top: str, waived: list[str]) -> list[dict]:
    """The check_setup and min pulse width/min period/clock gating/
    recovery/removal findings for one corner's run_corner() result."""
    out = []
    for kind, items in r["check_setup"].items():
        if kind == "multiple_clock":
            continue
        if kind == "unconstrained_endpoint":
            items = [i for i in items if not _waiver_of(i, waived)]
            if not items:
                continue
        why = SETUP_WHY.get(kind, f"check_setup: {kind}")
        out.append(checklib.violation(
            "timing", "error", None, top,
            kind if kind in SETUP_WHY else "check_setup", items[:50],
            f"corner {r['corner']}: {len(items)} {why}"
            f"{': ' + _shown(items) if items else ''}",
            "opensta", corner=r["corner"]))
    ideal = r.get("ideal_clocks") or []
    if ideal:
        out.append(checklib.violation(
            "timing", "error", None, top, "ideal_clock", ideal[:50],
            f"corner {r['corner']}: {len(ideal)} clock(s) still ideal "
            f"(not propagated) after CTS: {_shown(ideal)} - post-route "
            "timing on an ideal clock ignores its skew and insertion delay; "
            "drop the SDC's unset_propagated_clock or set_propagated_clock "
            "on it", "opensta", corner=r["corner"]))
    for section, items in r["signoff"].items():
        if items:
            out.append(checklib.violation(
                "timing", "error", None, top, SIGNOFF_KINDS[section],
                items[:50], f"corner {r['corner']}: {section.replace('_', ' ')}: "
                f"{len(items)} violating pin(s)/group(s): {_shown(items)}",
                "opensta", corner=r["corner"]))
    return out


def jitter_source_violations(ws: Path, budgets: dict, top: str) -> list[dict]:
    """A budget's `source` is its evidence and a freshness input; one that
    is not there backs nothing, one with no figure in it backs nothing,
    and a budget under its own source's figure (#535) is not a budget."""
    out = []
    missing = sorted(b.source for b in budgets.values()
                     if b.source and not (ws / b.source).is_file())
    if missing:
        out.append(checklib.violation(
            "timing", "error", None, top, "clock_jitter_source_missing",
            missing,
            f"spec.yaml clock.jitter names source file(s) not in the "
            f"workspace: {', '.join(missing)} - write the jitter measure "
            "there or drop `source`", "opensta"))
    for clock, b in sorted(budgets.items()):
        if not b.source or b.source in missing:
            continue
        try:
            figure = clock_budget.source_ps_rms(
                (ws / b.source).read_text(errors="replace"))
        except clock_budget.SourceError as exc:
            out.append(checklib.violation(
                "timing", "error", None, top,
                "clock_jitter_source_unreadable", [clock, b.source],
                f"clock {clock}: jitter source {b.source} gives no figure: "
                f"{exc} - write {{\"ps_rms\": <ps>}} or {{\"corners\": "
                "{<corner>: {\"ps_rms\": <ps>}}} there", "opensta"))
            continue
        if b.ps_rms < figure:
            out.append(checklib.violation(
                "timing", "error", None, top, "clock_jitter_below_source",
                [clock, b.source],
                f"clock {clock}: spec.yaml clock.jitter ps_rms {b.ps_rms:g} "
                f"is below the {figure:g} ps rms its source {b.source} "
                f"measures - declare at least {figure:g}", "opensta"))
    return out


def clock_slack_floors(spec: dict) -> dict:
    """spec.yaml `timing.min_slack_ns`: {clock: {setup?, hold?}} (#497)."""
    floors = speclib.clock_slack_floors(spec)
    if floors is None:
        raise CheckError("spec.yaml timing.min_slack_ns must map each "
                         "clock to {setup?: ns, hold?: ns}, each a number "
                         ">= 0; spec_lint names it too")
    return floors


def clock_slack_violations(r: dict, floors: dict, top: str) -> list[dict]:
    """clock_slack_below for each floored clock side whose worst slack in
    one corner's run_corner() result is under its spec.yaml floor;
    clock_slack_unknown_clock for a floor on a clock the SDC never makes,
    clock_slack_no_path for a floored side the clock times no path on."""
    out = []
    corner = r["corner"]
    clocks = r.get("clocks") or {}
    for name, sides in sorted(floors.items()):
        if name not in clocks:
            out.append(checklib.violation(
                "timing", "error", None, top, "clock_slack_unknown_clock",
                [name], f"corner {corner}: spec.yaml timing.min_slack_ns "
                f"names clock {name!r}, which the signoff SDC never "
                f"creates (clocks: {', '.join(sorted(clocks)) or 'none'})"
                " - a floor on no clock is checked against nothing",
                "opensta", corner=corner))
            continue
        for side in ("setup", "hold"):
            if side not in sides:
                continue
            ws = clocks[name][f"{side}_ws"]
            floor = sides[side]
            if math.isinf(ws):
                out.append(checklib.violation(
                    "timing", "error", None, top, "clock_slack_no_path",
                    [name], f"corner {corner}: clock {name} captures no "
                    f"{side} path, so its {floor:g} ns floor in spec.yaml "
                    "timing.min_slack_ns is checked against nothing - "
                    "check the SDC or drop that floor", "opensta",
                    corner=corner))
            elif ws < floor:
                out.append(checklib.violation(
                    "timing", "error", None, top, "clock_slack_below",
                    [name], f"corner {corner}: clock {name} worst {side} "
                    f"slack {ws:.4f} ns is under its {floor:g} ns floor "
                    "(spec.yaml timing.min_slack_ns)", "opensta",
                    corner=corner))
    return out


def si_bound_waivers(spec: dict) -> dict:
    """spec.yaml `timing.si_bound_waived`: {endpoint: reason} excused from
    a negative crosstalk bound (#476)."""
    w = speclib.si_bound_waivers(spec)
    if w is None:
        raise CheckError("spec.yaml timing.si_bound_waived must map each "
                         "endpoint to a non-empty reason")
    return w


def si_bound_violations(r: dict, top: str, severity: str,
                        waived: dict | None = None) -> list[dict]:
    """A negative crosstalk bound on one corner's run_corner() result, one
    finding per side, naming the failing paths. A side whose every failing
    path ends at a `si_bound_waived` endpoint passes; a negative bound
    with no path listed still fails."""
    waived = waived or {}
    out = []
    for side, key, plain_key, factor in (
            ("setup", "si_setup_ws", "setup_ws", SI_SETUP_FACTOR),
            ("hold", "si_hold_ws", "hold_ws", SI_HOLD_FACTOR)):
        ws = r.get(key)
        if ws is None or math.isinf(ws) or ws >= 0:
            continue
        # worst first and at most SI_MAX_PATHS: OpenSTA's -group_path_count
        # is per path group, so a design with several clocks lists more,
        # in group order
        listed = r.get("si_paths", {}).get(
            "max" if side == "setup" else "min", [])
        if listed and all(end in waived for _, _, end in listed):
            continue
        paths = sorted(p for p in listed
                       if p[2] not in waived)[:SI_MAX_PATHS]
        named = [f"{start} -> {end} ({slack:.4f}ns)"
                 for slack, start, end in paths]
        out.append(checklib.violation(
            "timing", severity, None, top, "si_bound_violation",
            [end for _, _, end in paths],
            f"corner {r['corner']}: worst {side} slack {ws:.4f}ns with "
            f"coupling caps at Miller factor {factor:g} (plain "
            f"{r[plain_key]:.4f}ns at 1.0) - crosstalk can break "
            f"{len(paths)} path(s): {_shown(named)}; space or shield the "
            "victim net, or upsize its driver", "opensta",
            corner=r["corner"]))
    return out


XCHECK_CORNER = "nom_tt_025C_3v30"


def xcheck_corner(corners: list[str]) -> str:
    """The one corner the second-extractor cross-check runs on."""
    if XCHECK_CORNER in corners:
        return XCHECK_CORNER
    nom = [c for c in corners if c.startswith("nom_")]
    return (nom or corners)[0]


def _config_path(v, config: dict, pdk_root: Path) -> Path:
    """A resolved.json path, re-read under this toolchain's PDK root when
    it was recorded under another one."""
    p = Path(v)
    old = str(config.get("PDK_ROOT") or "").rstrip("/")
    if not p.exists() and old and str(p).startswith(old + "/"):
        return pdk_root / str(p)[len(old) + 1:]
    return p


def xcheck_inputs(config: dict, corner: str, pdk_root: Path):
    """(tech LEF, cell and extra LEFs) the harden run read for corner."""
    tech = config.get("TECH_LEFS")
    if isinstance(tech, dict):
        hits = [v for k, v in tech.items() if fnmatch.fnmatch(corner, k)]
        tech = hits[0] if hits else None
    if not tech:
        raise CheckError(f"the harden run's resolved.json has no TECH_LEFS "
                         f"entry for corner {corner!r} - re-run the harden "
                         "gate")
    lefs = []
    for key in ("CELL_LEFS", "EXTRA_LEFS"):
        v = config.get(key) or []
        lefs += [v] if isinstance(v, str) else list(v)
    if not lefs:
        raise CheckError("the harden run's resolved.json has no CELL_LEFS - "
                         "re-run the harden gate")
    return (_config_path(tech, config, pdk_root),
            [_config_path(v, config, pdk_root) for v in lefs])


def magic_tech(config: dict, pdk_root: Path) -> Path:
    """The PDK's magic tech file, which pexlib calibrates (#395)."""
    pdk = str(config.get("PDK") or "gf180mcuD")
    return pdk_root / pdk / "libs.tech" / "magic" / f"{pdk}.tech"


def pex_xcheck(r: dict, final_dir: Path, top: str, config: dict,
               pdk_root: Path, work_dir: Path) -> dict:
    """pexlib.compare() of magic against corner r's SPEF on the nets of
    r's critical paths, with the corner named. No usable net is a refusal,
    except on a corner no clock reaches: clock_unconstrained already fails
    that one by name, and there is no path to pick nets from."""
    corner = r["corner"]
    paths = r["critical_paths"] or []
    nets = pexlib.critical_nets(paths)
    out = {"corner": corner, "extractor": "magic"}
    if not nets:
        if math.isinf(r["setup_ws"]) and math.isinf(r["hold_ws"]):
            return {**out, **pexlib.compare([], {}, {}, {}, {}),
                    "skipped": "no clock reaches any path in this corner"}
        raise CheckError(
            f"second-extractor cross-check (corner {corner}): OpenSTA "
            f"listed {len(paths)} critical path(s) but none names a net "
            "with a finite slack, so there is nothing to cross-check - "
            f"see the corner's log in {work_dir}")
    bucket = corner.split("_", 1)[0]
    spef = final_dir / "spef" / bucket / f"{top}.{bucket}.spef"
    def_path = final_dir / "def" / f"{top}.def"
    tech_lef, lefs = xcheck_inputs(config, corner, pdk_root)
    try:
        def_text = def_path.read_text(encoding="utf-8")
        # the cell masters on the critical nets, extracted on their own
        # too: their in-cell pin C is not OpenRCX's (pexlib, #581)
        masters, conn = pexlib.def_net_pins(def_text)
        cells = sorted({masters[i] for n, *_ in nets
                        for i, _ in conn.get(n, []) if i in masters})
        caps, res, pin_c = pexlib.extract(
            EDA_BIN, checklib.run_tool, tech_lef, lefs, def_path, top,
            work_dir / "pex_xcheck", TIMEOUT_S,
            magic_tech=magic_tech(config, pdk_root), cells=cells)
        vias, cuts = pexlib.lef_via_r(tech_lef.read_text(encoding="utf-8"))
        via_r = pexlib.def_via_r(def_text, vias, cuts)
        rcx = pexlib.parse_spef(spef.read_text(encoding="utf-8"))
        # and the R of each of their pins' metal (#625)
        pin_r = pexlib.cell_pin_r(work_dir / "pex_xcheck", cells)
    except (pexlib.PexError, OSError, ValueError) as exc:
        # ValueError: a number pexlib cannot read (a min:typ:max
        # triplet) or a file that is not UTF-8
        raise CheckError(f"second-extractor cross-check (corner {corner}): "
                         f"{exc}") from exc
    found = pexlib.compare(nets, rcx, caps, res, via_r,
                           pexlib.net_cell_c(masters, conn, pin_c),
                           pexlib.net_cell_c(masters, conn, pin_r))
    if not found["nets"]:
        raise CheckError(
            f"second-extractor cross-check (corner {corner}): none of the "
            f"{len(nets)} critical net(s) has both an OpenRCX and a magic "
            f"figure ({_shown(found['unmatched'])}) - see "
            f"{work_dir / 'pex_xcheck' / 'magic.log'}")
    return {**out, **found}


def pex_violations(x: dict, top: str, severity: str) -> list[dict]:
    """One `pex_mismatch` naming every critical net the two extractors
    disagree on (or that only one of them has)."""
    bad = [n for n in x["nets"] if n["c_mismatch"] or n["r_mismatch"]]
    if not bad and not x["unmatched"]:
        return []
    def fig(n, q, unit):
        # C and R as judged, with magic's in-cell pin C (and per-pin
        # offset) and in-cell pin R taken off; no ratio
        # when OpenRCX's figure is 0: show both figures
        ratio, mag = ((n["c_ratio_less_pins"], n["magic_c_less_pins_ff"])
                      if q == "c" else (n["r_ratio_less_pins"],
                                        n["magic_r_less_pins_ohm"]))
        if ratio is not None:
            return f"{q.upper()} x{ratio}"
        return f"{q.upper()} {mag} against {n[f'rcx_{q}_{unit}']} {unit}"
    named = [f"{n['net']} ({fig(n, 'c', 'ff')}, {fig(n, 'r', 'ohm')})"
             for n in bad]
    msg = (f"corner {x['corner']}: magic and OpenRCX disagree on "
           f"{len(bad)} of {len(x['nets'])} critical net(s) beyond "
           f"x{1 + pexlib.C_TOL:g} and {pexlib.C_FLOOR_FF:g} fF on C "
           f"(magic less its in-cell pin C and {pexlib.C_PIN_FF:g} fF a "
           "pin) / "
           f"{pexlib.R_TOL:.0%} and {pexlib.R_FLOOR_OHM:g} ohm on R (magic "
           "less its in-cell pin R): "
           f"{_shown(named)}")
    if x["unmatched"]:
        msg += (f"; {len(x['unmatched'])} critical net(s) only one "
                f"extractor has: {_shown(x['unmatched'])}")
    msg += ("; read the per-net ratios in the report's pex_xcheck before "
            "trusting those nets' timing; a net past both is not an "
            "extractor's offset (pexlib's docstring) but a SPEF that does "
            "not hold the routed metal - re-run harden's extraction")
    return [checklib.violation(
        "timing", severity, None, top, "pex_mismatch",
        [n["net"] for n in bad] + x["unmatched"], msg, "magic",
        corner=x["corner"])]


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workspace", required=True, help="block workspace")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)

    ws = Path(args.workspace).resolve()
    spec = speclib.load_spec(ws / "spec" / "spec.yaml")
    top = ttlib.wrapper_name(spec)
    final_dir = ws / "harden" / "runs" / "run" / "final"
    lib_dir = final_dir / "lib"
    if not lib_dir.is_dir():
        raise CheckError(f"no {lib_dir} - the harden gate has not produced "
                         "a hardened design to time yet")
    corners = sorted(p.name for p in lib_dir.iterdir() if p.is_dir())
    if not corners:
        raise CheckError(f"{lib_dir} has no corner subdirectories")

    waived = unconstrained_waivers(spec)
    try:
        budgets = clock_budget.budgets(spec)
    except clock_budget.ClockBudgetError as exc:
        raise CheckError(f"spec.yaml {exc}; spec_lint names it too") from exc
    si_severity = si_bound_severity()
    si_waived = si_bound_waivers(spec)
    floors = clock_slack_floors(spec)
    pex_severity = pex_xcheck_severity()
    pdk_root = _pdk_root()
    sdc, env_tcl = signoff_sdc(ws, final_dir.parent, pdk_root)
    work_dir = ws / "log" / "timing_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    xc_corner = xcheck_corner(corners)
    results = [run_corner(final_dir, top, corner, pdk_root, work_dir,
                          sdc, env_tcl, critical=corner == xc_corner)
              for corner in corners]
    xc = pex_xcheck(next(r for r in results if r["corner"] == xc_corner),
                    final_dir, top, resolved_config(ws, final_dir.parent),
                    pdk_root, work_dir)

    async_pins = async_release_pins(
        final_dir, top, ttlib.stdcell_liberty_path(corners[0], pdk_root),
        work_dir)

    violations = []
    corners_out = {}
    for r in results:
        inf_sides = [side for side, key in (("setup", "setup_ws"),
                                            ("hold", "hold_ws"))
                    if math.isinf(r[key])]
        if inf_sides:
            violations.append(checklib.violation(
                "timing", "error", None, top, "clock_unconstrained", [],
                f"corner {r['corner']}: worst {' and '.join(inf_sides)} "
                "slack is unconstrained (INF) - no clock reaches any path "
                "in this corner; check the SDC's clock port against "
                "spec.yaml's clock.domains mapped through tt_pins",
                "opensta", corner=r["corner"]))
        else:
            if r["setup_ws"] < 0:
                violations.append(checklib.violation(
                    "timing", "error", None, top, "setup_violation", [],
                    f"corner {r['corner']}: worst setup slack {r['setup_ws']:.4f}ns",
                    "opensta", corner=r["corner"]))
            if r["hold_ws"] < 0:
                violations.append(checklib.violation(
                    "timing", "error", None, top, "hold_violation", [],
                    f"corner {r['corner']}: worst hold slack {r['hold_ws']:.4f}ns",
                    "opensta", corner=r["corner"]))
        for line in r["violators"]:
            violations.append(checklib.violation(
                "timing", "error", None, top, "slew_or_cap_or_fanout_violation",
                [], f"corner {r['corner']}: {line}", "opensta",
                corner=r["corner"]))
        violations.extend(signoff_violations(r, top, waived))
        violations.extend(async_release_violations(r, top, async_pins,
                                                   waived))
        violations.extend(si_bound_violations(r, top, si_severity,
                                              si_waived))
        violations.extend(clock_slack_violations(r, floors, top))
        violations.extend(uncertainty_violations(
            r["clock_uncertainty"], budgets, top, r["corner"],
            r.get("pin_uncertainty", ()), r.get("uncertainty_via_inter", ())))
        corners_out[r["corner"]] = {
            "setup_ws": None if "setup" in inf_sides else r["setup_ws"],
            "hold_ws": None if "hold" in inf_sides else r["hold_ws"],
            "clocks": {n: {k: _finite(v) for k, v in c.items()}
                       for n, c in sorted(r.get("clocks", {}).items())},
            "multiple_clock": r["check_setup"].get("multiple_clock", []),
            "clock_uncertainty_ns": r["clock_uncertainty"],
            "si_bound_setup_ws": _finite(r.get("si_setup_ws")),
            "si_bound_hold_ws": _finite(r.get("si_hold_ws")),
            "si_bound_waived_hit": sorted(
                {end for side in ("max", "min")
                 for _, _, end in r.get("si_paths", {}).get(side, [])
                 if end in si_waived})}

    violations.extend(jitter_source_violations(ws, budgets, top))
    violations.extend(pex_violations(xc, top, pex_severity))
    extra = {"si_bound": {"severity": si_severity, "waived": si_waived,
                          "setup_factor": SI_SETUP_FACTOR,
                          "hold_factor": SI_HOLD_FACTOR},
             "pex_xcheck": {"severity": pex_severity, **xc}}
    if floors:
        extra["min_slack_ns"] = floors
    if budgets:
        extra["clock_budgets"] = {
            n: {"ps_rms": b.ps_rms, "cycles": b.cycles,
                "accumulation": b.accumulation, "sigma": b.sigma,
                "source": b.source, "required_ns": round(b.required_ns, 4)}
            for n, b in sorted(budgets.items())}
    payload = checklib.report(SCRIPT, ws / "harden", violations, top=top,
                              corners=corners_out, **extra)
    return payload, args.out


def main(argv=None) -> int:
    return checklib.cli_wrap(SCRIPT, lambda: run(argv), argv)


if __name__ == "__main__":
    raise SystemExit(main())
