#!/usr/bin/env python
"""check_synth.py - the synth gate (docs/design.md 1.5, "### M3.").

    check_synth.py --workspace DIR [--out FILE]

Runs yosys (through `bin/eda`) over rtl/*.v: `read_liberty -lib` of the
chosen standard-cell liberty (so the RTL may instantiate its cells directly),
generic `synth -flatten -top`, then `dfflibmap`/`abc` against that same
liberty, writing the mapped netlist to `synth/<top>.v` (and its JSON to
`synth/<top>.json`).

Why flattened: on a hierarchical netlist `stat` prints one section per
module, and the last one - the top's - lists the design's own submodules
(and a "submodules" summary row) as if they were cells, while the cells
inside those submodules are never seen at all. A latch or unmapped cell in
a submodule would pass and every submodule would fail as a cell missing
from the liberty. Flattened, the top's one section holds every leaf cell,
and the area is the whole design's. Flattening could only cost a cell the
design hand-instantiated, so spec.yaml's `must_keep` (instance or net
names, the same list the optimiser keeps - docs/design.md section 4) is
checked on the flattened netlist: a name it no longer has is a finding.
`flatten` leaves one `$scopeinfo` cell per former instance - names only,
no logic, no area - and they are deleted before `stat`, so they are never
read as unmapped cells.

Which liberty: spec.yaml's optional `std_cell: {library, corner}` (e.g.
`{library: gf180mcu_fd_sc_mcu7t5v0, corner: tt_025C_3v30}`). Without it, a
spec that names a Tiny Tapeout target (`tt_pins` or `tiles`) gets the TT GF
template's own synthesis liberty (the vendored tech.py's `LIB_SYNTH`,
gf180mcu_fd_sc_mcu7t5v0 tt_025C_3v30 - the library LibreLane hardens it
with), and any other spec gets gf180mcu_fd_sc_mcu9t5v0 tt_025C_5v00.
`--liberty` overrides all three.

Pass criteria (gates.yaml `synth` row): no latches, unmapped cells or
combinational loops, no `must_keep` name lost; area recorded.
  combinational loop  yosys's own `synth`/`opt` passes ALREADY detect and
                       print "Warning: found logic loop in module ..." as
                       part of the normal flow (proved empirically - no
                       extra `check`/`torder` pass is needed, and ABC even
                       goes on to break the loop and finish the run anyway,
                       so a missing check here would let a real combinational
                       loop through silently). This is gates.yaml's own
                       named fault for this gate.
  cell not in liberty  a cell the RTL instantiates by name that the chosen
                       liberty does not define: yosys's `hierarchy` refuses
                       the unknown module, or (when the RTL carries its own
                       blackbox stub of it) it survives into the netlist
                       under a name the liberty has no `cell(...)` for.
                       Either way it is a finding naming the liberty, never
                       a pass over a netlist the chosen library cannot build.
  unmapped cell        after `abc -liberty`, every surviving cell should be
                       a cell of the chosen liberty; anything
                       still named `$...` (yosys's internal generic cell
                       types - never a legal Verilog/liberty identifier
                       prefix) never got mapped.
  latch                a gf180mcu latch cell survives all the way to the
                       final netlist (`..._lat*_..` - checked directly
                       against the liberty's own cell names, e.g.
                       `gf180mcu_fd_sc_mcu9t5v0__latq_1`; `..._dly*_..`
                       delay cells are NOT latches and must not match).
                       Defense in depth: `lint` (verilator) already catches
                       an inferred latch pre-synthesis; this is the same
                       check one stage later, in case something reaches
                       synth without going through lint first.
  must_keep removed    a spec.yaml `must_keep` name that neither a cell nor
                       a net of the flattened top carries (`<name>`, a
                       hierarchical `....<name>` or anything under
                       `<name>.`) - optimised or flattened away.
  doc cell stale       (#531, a warning) spec/spec.md or a spec.yaml
                       requirement text names a liberty cell (full name, or
                       the short `dffq_1` after `__`) that the synthesized
                       netlist never instantiates and no spec.yaml macro
                       is: the text describes a design that is gone.
                       `doc_cell_not_in_netlist`, naming the file and line;
                       cells only layout adds (fill, tie, clock tree,
                       hold-fix delays) are never looked for.
`check -assert` was tried and rejected here: on this exact liberty/ABC
recipe it reports "Wire counter8.count[N] is used but has no driver" on
every clean, correctly-synthesized design (verified against the final
`write_verilog` output, which DOES drive every such bit from a DFF's Q pin -
`check`'s own port-driver bookkeeping just does not survive ABC's blif
round-trip for an output driven directly by a mapped flop). Using it
would fail every clean design in this flow, so this gate parses yosys's own
free-text warnings and `stat`'s cell histogram directly instead.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ENGINE = SCRIPTS.parent
REPO = ENGINE.parent
sys.path.insert(0, str(ENGINE / "lib"))
import checklib  # noqa: E402
import speclib  # noqa: E402
from checklib import CheckError  # noqa: E402

SCRIPT = "check_synth"
EDA_BIN = REPO / "bin" / "eda"
# A wall ceiling only, ten times the old fixed limit: the tool is ended
# sooner when it stops making progress (checklib.STALL_S).
TIMEOUT_S = 1200.0
LIBS_REF_REL = "foss/pdks/gf180mcuD/libs.ref"
STD_CELL_LIBRARIES = ("gf180mcu_fd_sc_mcu7t5v0", "gf180mcu_fd_sc_mcu9t5v0")
DEFAULT_STD_CELL = {"library": "gf180mcu_fd_sc_mcu9t5v0",
                    "corner": "tt_025C_5v00"}
CORNER_RE = re.compile(r"^(tt|ss|ff)_n?\d+C_\dv\d\d$")
LIB_SYNTH_RE = re.compile(r"libs\.ref/(gf180mcu_fd_sc_\w+?)/lib/"
                          r"\1__(\w+)\.lib$")
LIB_CELL_RE = re.compile(r"^\s*cell\s*\(\s*\"?([\w$]+)\"?\s*\)", re.M)
MISSING_MODULE_RE = re.compile(
    r"Module `\\?(\S+?)' referenced in module `\\?(\S+?)'")

LOOP_RE = re.compile(r"found logic loop in module (\S+?):")
# yosys's own `synth`/`opt` passes print this for a net that is read but
# never driven, same as LOOP_RE's own logic-loop warning - no extra `check`
# pass needed (and `check -assert` was rejected above for false-positiving
# on every clean design's own flop-driven outputs; this text, from the
# ORDINARY flow, does not - proved empirically, same discipline as LOOP_RE).
# A bus bit reads "Wire top.\bus [0] is used ...", with a space before the
# index, so the name is everything up to " is used" (\S+ missed every bus
# bit; yosys 0.70 reports only the bit where 0.69 also named the port).
NO_DRIVER_RE = re.compile(r"Wire (.+?) is used but has no driver")
# `stat -liberty <lib>` prints a THREE-column breakdown (count, per-cell
# area, name - proved empirically; plain `stat` with no liberty prints only
# two) under a summary line of its own shape ("<N> <total-area> cells");
# CELLS_HEADER_RE finds that summary line so CELL_ROW_RE only ever reads
# the rows directly under it, never anything above (an unrelated earlier
# "<N> <name>" pair - "23 wires", "3 ports" - would otherwise false-match).
CELLS_HEADER_RE = re.compile(r"^\s*\d+\s+\S+\s+cells\s*$")
CELL_ROW_RE = re.compile(r"^\s*(\d+)\s+[0-9.eE+-]+\s+(\S+)\s*$")
AREA_RE = re.compile(r"Chip area for module '\\?(\S+?)':\s*([0-9.]+)")
LATCH_RE = re.compile(r"__lat[a-z]*_\d+$")
# #531: short cell names a spec's text may cite carry a drive strength, and
# the cells only layout adds are never in a synth netlist (doc_cell_names)
DRIVE_RE = re.compile(r"_\d+$")
PLACED_CELL_RE = re.compile(
    r"^(antenna|endcap|fill\w*|tie[hl]|clkbuf_\d+|clkinv_\d+|dly[a-d]_\d+)$")
# pre-PnR STA's per-corner worst slack, as LibreLane names it
SETUP_WS_RE = re.compile(r"^timing__setup__ws__corner:(.+)$")
HOLD_WS = "timing__hold__ws__corner:{}"
# OpenSTA's "no constrained path" slack is a huge or non-finite number
UNCONSTRAINED = 1e29
SYNTH_STEP = "*-yosys-synthesis"
STA_STEP = "*-openroad-staprepnr"
STA_STEP_ID = "OpenROAD.STAPrePNR"


def tt_std_cell() -> dict:
    """The TT GF template's own synthesis liberty, read from the vendored
    tech.py's `LIB_SYNTH` rather than typed a second time here."""
    import ttlib
    value = ttlib.gf180_tech().librelane_config.get("LIB_SYNTH", "")
    m = LIB_SYNTH_RE.search(value)
    if not m:
        raise CheckError(f"unexpected LIB_SYNTH shape in the vendored "
                         f"tech.py: {value!r}")
    return {"library": m.group(1), "corner": m.group(2)}


def choose_std_cell(spec: dict) -> dict:
    """{library, corner, source} for this spec: its own `std_cell`, else
    the TT template's when it names a TT target, else DEFAULT_STD_CELL."""
    want = spec.get("std_cell")
    if want is None:
        if spec.get("tt_pins") or spec.get("tiles"):
            return {**tt_std_cell(), "source": "tt_template"}
        return {**DEFAULT_STD_CELL, "source": "default"}
    if not isinstance(want, dict) or set(want) - {"library", "corner"}:
        raise CheckError("spec.yaml 'std_cell' must be a mapping with "
                         "'library' and optional 'corner' only")
    lib = want.get("library")
    if lib not in STD_CELL_LIBRARIES:
        raise CheckError(f"spec.yaml std_cell.library {lib!r} is not one of "
                         f"{', '.join(STD_CELL_LIBRARIES)}")
    corner = want.get("corner") or ("tt_025C_3v30"
                                    if lib == "gf180mcu_fd_sc_mcu7t5v0"
                                    else DEFAULT_STD_CELL["corner"])
    if not isinstance(corner, str) or not CORNER_RE.match(corner):
        raise CheckError(f"spec.yaml std_cell.corner {corner!r} is not a "
                         "liberty corner name like tt_025C_3v30")
    return {"library": lib, "corner": corner, "source": "spec"}


def liberty_path(root: Path, std_cell: dict) -> Path:
    lib = std_cell["library"]
    return (root / LIBS_REF_REL / lib / "lib"
            / f"{lib}__{std_cell['corner']}.lib")


def liberty_cells(liberty: Path) -> set[str]:
    return set(LIB_CELL_RE.findall(
        liberty.read_text(encoding="utf-8", errors="replace")))


def collect_sources(ws: Path) -> list[Path]:
    rtl_dir = ws / "rtl"
    files = sorted(rtl_dir.glob("*.v")) + sorted(rtl_dir.glob("*.sv"))
    if not files:
        raise CheckError(f"no .v/.sv files under {rtl_dir}")
    return checklib.order_sources(files)


def toolchain_root(timeout: float = 30.0) -> Path:
    proc = subprocess.run([str(EDA_BIN), "--print-toolchain-root"],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise CheckError("could not resolve the eda toolchain root: "
                         f"{(proc.stderr or proc.stdout).strip()}")
    return Path(proc.stdout.strip())


SLANG_SO = "foss/tools/slang-yosys-plugin/slang.so"


def pick_frontend(rtl_files: list[Path], root_fn=None) -> tuple[str, Path | None]:
    """("slang", plugin .so) when rtl/ holds any .sv file, else ("verilog",
    None) - one front end per design (#91). yosys's own read_verilog cannot
    read a package import (and `-sv` still fails on one), so SystemVerilog
    goes through yosys-slang; an all-.v design keeps read_verilog, so the
    Verilog corpus synthesizes exactly as it did. A .sv design with no
    plugin in the toolchain is a refusal, never a quiet fall back."""
    if not any(f.suffix == ".sv" for f in rtl_files):
        return "verilog", None
    so = (root_fn or toolchain_root)() / SLANG_SO
    if not so.is_file():
        raise CheckError(f"rtl/ holds SystemVerilog but the toolchain has no "
                         f"yosys-slang plugin at {SLANG_SO}")
    return "slang", so


def read_lines(ws: Path, top: str, rtl_files: list[Path],
               slang_so: Path | None) -> str:
    rel = [str(f.relative_to(ws)) for f in rtl_files]
    if slang_so is None:
        return chr(10).join(f'read_verilog {f}' for f in rel)
    return f"plugin -i {slang_so}\nread_slang --top {top} {' '.join(rel)}"


def run_yosys(ws: Path, top: str, rtl_files: list[Path], liberty: Path,
             out_v: Path, slang_so: Path | None = None
             ) -> tuple[str, list[tuple[str, str]]]:
    """(yosys output, missing) - `missing` lists (cell, module) pairs
    `hierarchy` refused because the liberty does not define that cell;
    when it is non-empty yosys stopped there and the output is partial.
    `slang_so` reads the design through yosys-slang (pick_frontend)."""
    script = ws / "log" / "synth.ys"
    script.parent.mkdir(parents=True, exist_ok=True)
    out_v.parent.mkdir(parents=True, exist_ok=True)
    out_v.with_suffix(".json").unlink(missing_ok=True)
    script.write_text(f"""\
read_liberty -lib {liberty}
{read_lines(ws, top, rtl_files, slang_so)}
hierarchy -top {top}
synth -flatten -top {top}
dfflibmap -liberty {liberty}
abc -liberty {liberty}
delete t:$scopeinfo
clean
stat -liberty {liberty}
write_verilog {out_v.relative_to(ws)}
write_json {out_v.with_suffix('.json').relative_to(ws)}
""", encoding="utf-8")
    try:
        proc = checklib.run_tool(
            [str(EDA_BIN), "yosys", "-s", str(script.relative_to(ws))],
            cwd=str(ws), capture_output=True, text=True,
            encoding="utf-8", errors="replace", wall=TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise CheckError(f"yosys synth {checklib.timeout_why(exc)}: "
                         f"{exc}") from exc
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        missing = sorted(set(MISSING_MODULE_RE.findall(output)))
        if missing:
            return output, missing
        raise CheckError(f"yosys exited {proc.returncode}: "
                         f"{output[-2000:]}")
    if "Chip area for module" not in output:
        raise CheckError("yosys never reached `stat` (no area line in its "
                         f"output) - the run did not complete: "
                         f"{output[-2000:]}")
    return output, []


def cell_histogram(output: str) -> dict[str, int]:
    """The FINAL `stat -liberty` cell breakdown - `stat` runs more than
    once during `synth`'s own internal passes (its generic-cell breakdown
    before dfflibmap/abc ever run is not what this gate wants), so only the
    rows under the LAST "<N> <area> cells" summary line (the post-abc,
    post-clean one this script's own script asked for) are counted."""
    lines = output.splitlines()
    header_i = None
    for i, line in enumerate(lines):
        if CELLS_HEADER_RE.match(line):
            header_i = i
    if header_i is None:
        raise CheckError("no '<N> <area> cells' summary line in yosys's "
                         "`stat -liberty` output")
    cells: dict[str, int] = {}
    for line in lines[header_i + 1:]:
        if not line.strip():
            break
        m = CELL_ROW_RE.match(line)
        if m:
            cells[m.group(2)] = int(m.group(1))
    return cells


def must_keep_missing(netlist_json: dict, top: str, names: list[str]) -> list[str]:
    """section 4: "`must_keep` cells are checked after synth". A name is
    kept when a cell (or a net, for a signal) of the flattened netlist is
    that name, ends in `.<name>`, or sits under instance `<name>.`."""
    mod = (netlist_json.get("modules") or {}).get(top) or {}
    have = set((mod.get("cells") or {}).keys()) | set(
        (mod.get("netnames") or {}).keys())
    have = {h.lstrip("\\") for h in have}
    missing = []
    for n in names:
        if not any(h == n or h.endswith("." + n) or h.startswith(n + ".")
                   for h in have):
            missing.append(n)
    return missing


def cell_violations(cells: dict[str, int], lib_name: str,
                    known: set[str]) -> list[dict]:
    """The mapped netlist's histogram judged: unmapped `$` cells, cells the
    liberty does not define, latch cells."""
    out = []
    for name in sorted(n for n in cells if n.startswith("$")):
        out.append(checklib.violation(
            "synth", "error", None, None, "unmapped_cell", [],
            f"{cells[name]} instance(s) of {name} were never mapped to "
            f"{lib_name}", "yosys"))
    for name in sorted(n for n in cells
                       if not n.startswith("$") and n not in known):
        out.append(checklib.violation(
            "synth", "error", None, None, "cell_not_in_liberty", [],
            f"{cells[name]} instance(s) of {name} survive in the netlist but "
            f"{lib_name} does not define that cell (a blackbox stub in "
            "rtl/ hides it from yosys) - pick the library that has it "
            "(spec.yaml std_cell) or use a cell this one has", "yosys"))
    for name in sorted(n for n in cells if LATCH_RE.search(n)):
        out.append(checklib.violation(
            "synth", "error", None, None, "latch", [],
            f"{cells[name]} instance(s) of latch cell {name} in the "
            "synthesized netlist", "yosys"))
    return out


def log_violations(log: str) -> list[dict]:
    """Combinational loops and undriven nets from yosys's own warnings."""
    out = []
    for mod in sorted(set(LOOP_RE.findall(log))):
        out.append(checklib.violation(
            "synth", "error", None, mod, "combinational_loop", [],
            f"yosys found a combinational logic loop in module {mod}",
            "yosys"))
    for wire in sorted(set(NO_DRIVER_RE.findall(log))):
        out.append(checklib.violation(
            "synth", "error", None, None, "no_driver", [],
            f"yosys found {wire} used but never driven", "yosys"))
    return out


def must_keep_violations(nl: dict, top: str, keep: list[str]) -> list[dict]:
    return [checklib.violation(
        "synth", "error", None, top, "must_keep_removed", [],
        f"spec.yaml must_keep names {name}, but no cell or net of the "
        "flattened netlist carries it - mark the instance and its nets "
        "(* keep *) so synthesis cannot remove it", "yosys")
        for name in must_keep_missing(nl, top, keep)]


def doc_cell_names(known: set[str]) -> set[str]:
    """The cell names a spec's text could cite: each liberty cell's full
    name and, when it ends in a drive strength (`dffq_1`), the part after
    `__`. A bare short name with no drive (`hold`, `antenna`) is an English
    word as often as a cell, so only its full name counts. Cells the layout
    steps add after synthesis (fill, endcap, antenna, tie, clock-tree
    buffers and inverters, hold-fix delays) are left out: the synth netlist
    never has them, so a spec naming one is not stale."""
    names = set()
    for full in known:
        lib, sep, short = full.partition("__")
        if not sep or not lib or PLACED_CELL_RE.match(short):
            continue
        names.add(full)
        if DRIVE_RE.search(short):
            names.add(short)
    return names


def doc_cell_violations(ws: Path, spec: dict, known: set[str],
                        cells: dict[str, int]) -> list[dict]:
    """#531: a cell named in spec/spec.md or a spec.yaml requirement text
    that the synthesized netlist never instantiates - the text describes a
    design that is no longer there (a stage written up as dffq_1 that is now
    dffrnq_2). A warning naming the file and line; the gate still fails on
    errors only. A listed spec.yaml macro counts as instantiated."""
    names = doc_cell_names(known)
    if not names:
        return []
    have = {c for c in cells if not c.startswith("$")}
    have |= {str(m.get("cell")) for m in spec.get("macros") or []
             if isinstance(m, dict) and m.get("cell")}
    have |= {c.partition("__")[2] for c in have if "__" in c}
    word = re.compile(r"(?<![\w$])(" + "|".join(
        re.escape(n) for n in sorted(names, key=len, reverse=True))
        + r")(?![\w$])")
    out, seen = [], set()

    def flag(file: str, line: int | None, name: str, where: str,
             refs: list[str]) -> None:
        if name in have or (file, line, name) in seen:
            return
        seen.add((file, line, name))
        out.append(checklib.violation(
            "synth", "warning", file, spec.get("top"),
            "doc_cell_not_in_netlist", [name, *refs],
            f"{where} names cell {name}, which the synthesized netlist "
            "never instantiates - update the text to the cells the design "
            "uses now, or instantiate the one it describes", "spec",
            line=line, cell=name))

    md = ws / "spec" / "spec.md"
    if md.is_file():
        for n, text in enumerate(md.read_text(
                encoding="utf-8", errors="replace").splitlines(), 1):
            for m in word.finditer(text):
                flag("spec/spec.md", n, m.group(1), f"spec/spec.md:{n}", [])

    yaml_path = ws / "spec" / "spec.yaml"
    raw = (yaml_path.read_text(encoding="utf-8", errors="replace")
           .splitlines() if yaml_path.is_file() else [])
    for req in spec.get("requirements") or []:
        if not isinstance(req, dict) or not isinstance(req.get("text"), str):
            continue
        rid = str(req.get("id") or "")
        start = next((i for i, t in enumerate(raw)
                      if rid and re.search(r"\bid:\s*['\"]?"
                                           + re.escape(rid)
                                           + r"['\"]?\s*$", t)), 0)
        for m in word.finditer(req["text"]):
            name = m.group(1)
            hit = re.compile(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])")
            line = next((i + 1 for i in range(start, len(raw))
                         if hit.search(raw[i])), None)
            flag("spec/spec.yaml", line, name,
                 f"requirement {rid or '?'}'s text"
                 + (f" (spec/spec.yaml:{line})" if line else ""),
                 [rid] if rid else [])
    return out


def spec_must_keep(spec: dict) -> list[str]:
    keep = spec.get("must_keep") or []
    if not isinstance(keep, list) or not all(
            isinstance(n, str) and n.strip() for n in keep):
        raise CheckError("spec.yaml 'must_keep' must be a list of instance "
                         "or net names")
    return keep


def recipe(spec: dict) -> str:
    """`librelane` for a spec harden builds (it has `tt_pins`): the gate runs
    LibreLane's own synthesis and pre-PnR STA, so synth judges the netlist
    and timing harden will build from. `generic` for anything else."""
    return "librelane" if spec.get("tt_pins") else "generic"


def _one(run_dir: Path, pattern: str) -> Path | None:
    hits = sorted(run_dir.glob(pattern))
    return hits[-1] if hits else None


def _finite_slack(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and abs(v) < UNCONSTRAINED else None


def sta_corners(metrics: dict) -> dict[str, dict]:
    """{corner: {setup_ws, hold_ws}} from a STAPrePNR state_out.json's
    metrics; a slack with no constrained path behind it reads None."""
    out = {}
    for key in sorted(metrics):
        m = SETUP_WS_RE.match(key)
        if not m:
            continue
        corner = m.group(1)
        out[corner] = {"setup_ws": _finite_slack(metrics[key]),
                       "hold_ws": _finite_slack(
                           metrics.get(HOLD_WS.format(corner)))}
    return out


def setup_violations(corners: dict[str, dict], top: str, domain: str | None,
                     period, nominal: str) -> list[dict]:
    """Negative pre-PnR setup slack. An error at `nominal`, the synthesis
    liberty's own corner: logic too deep for the clock at typical. A warning
    at ss/ff: the netlist is not yet buffered or sized, and harden's resizer
    repairs those paths (riscv misses ss by 53 ns on a 150 ns clock here and
    closes at +5 ns after routing); the timing gate judges every corner."""
    if nominal not in corners:
        raise CheckError(
            f"pre-PnR STA reported no corner {nominal} (the synthesis "
            f"liberty's), only {sorted(corners)} - the gate's timing rule "
            "could not be applied, which is a refusal")
    if corners[nominal]["setup_ws"] is None:
        # every TT wrapper has clk and I/O delays on it: no constrained path
        # at typical means the clock never reached STA, not that it is met
        raise CheckError(
            f"pre-PnR STA found no constrained setup path at {nominal} - "
            "the clock was not applied (check harden/constraints.sdc and "
            "spec.yaml clock), so timing was not checked, which is a refusal")
    clock = f"clock {domain or '(unnamed)'} at {period} ns"
    out = []
    for corner, c in sorted(corners.items()):
        if c["setup_ws"] is None or c["setup_ws"] >= 0:
            continue
        hard = corner == nominal
        out.append(checklib.violation(
            "synth", "error" if hard else "warning", None, top,
            "synth_setup_unmet", [corner],
            f"pre-PnR STA of the synthesized netlist misses setup by "
            f"{-c['setup_ws']:.3f} ns at corner {corner} on spec.yaml's "
            f"{clock}" + (
                " - at the typical corner, before any wire is drawn; "
                "shorten the worst path or relax clock.period_ns" if hard
                else " - harden's resizer may still repair it; the timing "
                "gate decides after routing"),
            "opensta", corner=corner, setup_ws=c["setup_ws"]))
    return out


def run_librelane(ws: Path, spec: dict, top: str, keep: list[str],
                  liberty_arg: str | None):
    """LibreLane's flow up to and including pre-PnR STA, in synth/ (never
    harden/, whose config.json is harden's own output)."""
    import check_harden
    import ttlib
    std_cell = {**tt_std_cell(), "source": "tt_template"}
    want = spec.get("std_cell")
    if want is not None and (not isinstance(want, dict)
                             or want.get("library") != std_cell["library"]
                             or want.get("corner") not in (
                                 None, std_cell["corner"])):
        raise CheckError(
            f"spec.yaml std_cell {want!r} is not the library LibreLane "
            f"synthesizes a TT block with ({std_cell['library']} "
            f"{std_cell['corner']}, the template's LIB_SYNTH) - drop "
            "std_cell from a spec with tt_pins")
    liberty = liberty_path(toolchain_root(), std_cell)
    if liberty_arg and Path(liberty_arg).resolve() != liberty.resolve():
        raise CheckError(
            f"--liberty {liberty_arg} is not the liberty LibreLane "
            f"synthesizes a TT block with ({liberty.name}); a spec with "
            "tt_pins is synthesized with the template's own")
    std_cell["liberty"] = liberty.name
    wrapper = ttlib.wrapper_name(spec)
    synth_dir = ws / "synth"
    synth_dir.mkdir(parents=True, exist_ok=True)

    flow, _ = check_harden.run([
        "--workspace", str(ws), "--to", STA_STEP_ID, "--run-tag", "synth",
        "--dir", str(synth_dir)])
    run_dir = Path(flow["run_dir"])
    flow_failed = [v for v in flow.get("violations", [])
                   if v.get("kind") == "flow_step_failed"]

    violations = []
    step = _one(run_dir, SYNTH_STEP)
    log_path = step / "yosys-synthesis.log" if step else None
    log_read = bool(log_path and log_path.is_file())
    log = (log_path.read_text(encoding="utf-8", errors="replace")
           if log_read else "")
    for cell, mod in sorted(set(MISSING_MODULE_RE.findall(log))):
        violations.append(checklib.violation(
            "synth", "error", None, mod, "cell_not_in_liberty", [],
            f"module {mod} instantiates {cell}, which {liberty.name} does "
            "not define - use a cell this library has", "yosys"))
    violations += log_violations(log)

    cells, area, nl, netlist = {}, None, None, None
    stat_path = step / "reports" / "stat.json" if step else None
    if stat_path and stat_path.is_file():
        try:
            design = json.loads(stat_path.read_text(
                encoding="utf-8"))["design"]
            cells = {str(k): int(v) for k, v in
                     (design.get("num_cells_by_type") or {}).items()}
            area = design.get("area")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            cells = {}
    known = liberty_cells(liberty)
    violations += cell_violations(cells, liberty.name, known)
    if cells:
        violations += doc_cell_violations(ws, spec, known, cells)

    nl_v = step / f"{wrapper}.nl.v" if step else None
    nl_json = step / f"{wrapper}.nl.v.json" if step else None
    if nl_v and nl_v.is_file() and nl_json.is_file():
        # not synth/<wrapper>.v: that is the wrapper RTL synth/config.json
        # names as a source
        out_v = synth_dir / f"{wrapper}.nl.v"
        shutil.copyfile(nl_v, out_v)
        netlist = str(out_v.relative_to(ws))
        try:
            text = nl_json.read_text(encoding="utf-8")
            # Yosys writes absolute src paths; keep them workspace-relative
            # so the committed netlist names no host path
            for root in {str(ws.resolve()), str(ws.absolute())}:
                text = text.replace(root + "/", "")
            (synth_dir / f"{wrapper}.nl.json").write_text(
                text, encoding="utf-8")
            nl = json.loads(text)
        except (OSError, ValueError):
            nl = None
    if nl is not None:
        violations += must_keep_violations(nl, wrapper, keep)

    corners = {}
    sta = _one(run_dir, STA_STEP)
    if sta and (sta / "state_out.json").is_file():
        try:
            corners = sta_corners(json.loads(
                (sta / "state_out.json").read_text(encoding="utf-8"))
                .get("metrics") or {})
        except (OSError, ValueError, AttributeError):
            corners = {}
    try:
        domain = ttlib.primary_domain(spec)
    except ttlib.TTError as exc:
        raise CheckError(str(exc)) from exc
    if corners:
        violations += setup_violations(
            corners, top, domain, (spec.get("clock") or {}).get("period_ns"),
            f"nom_{std_cell['corner']}")

    if flow_failed and not any(v["severity"] == "error"
                               for v in violations):
        # nothing specific explains the stop: the failed step is the finding
        violations += [{**v, "check": "synth"} for v in flow_failed]
    if not any(v["severity"] == "error" for v in violations):
        if not log_read:
            raise CheckError(
                f"LibreLane's synthesis left no yosys-synthesis.log under "
                f"{run_dir} - loops, undriven nets and missing cells were "
                "not checked, which is a refusal")
        if not cells:
            raise CheckError(
                "LibreLane's synthesis left no cell histogram "
                f"(stat.json) under {run_dir} - an unread netlist is a "
                "refusal, never a pass")
        if nl is None:
            raise CheckError(f"LibreLane wrote no readable {wrapper}.nl.v"
                             ".json, so must_keep could not be checked")
        if not corners:
            raise CheckError(
                f"pre-PnR STA wrote no per-corner setup slack under "
                f"{run_dir} - timing was not checked, which is a refusal")
        if area is None:
            raise CheckError("LibreLane's stat.json has no design area")

    return checklib.report(
        SCRIPT, ws / "rtl", violations, top=top, std_cell=std_cell,
        recipe="librelane", cells=dict(sorted(cells.items())), area=area,
        cell_count=sum(cells.values()),
        non_liberty_cells=sum(v for n, v in cells.items() if n not in known),
        netlist=netlist, frontend="librelane", corners=corners,
        run_dir=str(run_dir.relative_to(ws.resolve())))


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workspace", required=True, help="block workspace")
    ap.add_argument("--liberty", help="override the liberty file "
                    "(default: spec.yaml's std_cell, else the TT template's "
                    "for a TT target, else mcu9t5v0 tt_025C_5v00)")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)

    ws = Path(args.workspace)
    spec = speclib.load_spec(ws / "spec" / "spec.yaml")
    top = spec.get("top")
    if not isinstance(top, str) or not top.strip():
        raise CheckError("spec.yaml has no non-empty 'top' - run spec_lint "
                         "first")
    keep = spec_must_keep(spec)
    if recipe(spec) == "librelane":
        return run_librelane(ws, spec, top, keep, args.liberty), args.out
    rtl_files = collect_sources(ws)
    if args.liberty:
        std_cell = {"library": None, "corner": None, "source": "--liberty"}
        liberty = Path(args.liberty)
    else:
        std_cell = choose_std_cell(spec)
        liberty = liberty_path(toolchain_root(), std_cell)
    if not liberty.is_file():
        raise CheckError(f"liberty file not found: {liberty}")
    std_cell["liberty"] = liberty.name

    out_v = ws / "synth" / f"{top}.v"
    frontend, slang_so = pick_frontend(rtl_files)
    output, missing = run_yosys(ws, top, rtl_files, liberty, out_v, slang_so)

    violations = []
    for cell, mod in missing:
        violations.append(checklib.violation(
            "synth", "error", None, mod, "cell_not_in_liberty", [],
            f"module {mod} instantiates {cell}, which {liberty.name} does "
            "not define - pick the library that has it (spec.yaml "
            "std_cell) or use a cell this one has", "yosys"))
    if missing:
        payload = checklib.report(SCRIPT, ws / "rtl", violations, top=top,
                                  std_cell=std_cell, cells={}, area=None,
                                  netlist=None, frontend=frontend,
                                  recipe="generic")
        return payload, args.out

    violations += log_violations(output)

    cells = cell_histogram(output)
    if not cells:
        raise CheckError("yosys's synthesized netlist has no cells at all "
                         "- an empty netlist is a refusal, never a pass")
    known = liberty_cells(liberty)
    violations += cell_violations(cells, liberty.name, known)

    netlist_json = out_v.with_suffix(".json")
    try:
        nl = json.loads(netlist_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CheckError(f"yosys wrote no readable {netlist_json.name}, so "
                         f"must_keep could not be checked: {exc}") from exc
    violations += must_keep_violations(nl, top, keep)
    violations += doc_cell_violations(ws, spec, known, cells)

    m = AREA_RE.search(output)
    area = float(m.group(2)) if m else None
    if area is None and not violations:
        raise CheckError("no 'Chip area for module' figure in yosys's "
                         "output - area could not be recorded")

    payload = checklib.report(
        SCRIPT, ws / "rtl", violations, top=top, std_cell=std_cell,
        cells={k: v for k, v in sorted(cells.items())}, area=area,
        # totals a `check: measure` bound can name (measurelib.py, #89)
        cell_count=sum(cells.values()),
        non_liberty_cells=sum(v for n, v in cells.items() if n not in known),
        netlist=str(out_v.relative_to(ws)), frontend=frontend,
        recipe="generic")
    return payload, args.out


def main(argv=None) -> int:
    return checklib.cli_wrap(SCRIPT, lambda: run(argv), argv)


if __name__ == "__main__":
    raise SystemExit(main())
