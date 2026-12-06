"""sdclint - read a design SDC the way harden will, before harden runs
(issue #554).

LibreLane reads harden/flow.sdc (ttlib.flow_sdc_text: its base.sdc, then
the design's harden/constraints.sdc) in OpenSTA, and an SDC that names a
port or pin the netlist does not have only warns there: the constraint is
dropped and the run signs off timing it never checked. The harden gate
therefore reads that same flow.sdc itself first, on the TT wrapper
synthesised with yosys (flattened, as LibreLane's own synthesis is), under
the ::env LibreLane resolves from harden/config.json, and refuses it when:

  - the design SDC sets its time unit to anything but ns (set_cmd_units /
    set_units -time): every number after it is read in that unit, and the
    reports LibreLane, the spec and the gates read back are in ns;
  - read_sdc prints any Warning or Error: a get_ports/get_pins/get_nets
    that matched nothing, a bad option, a proc that raised;
  - a timing exception (set_false_path, set_multicycle_path,
    set_max_delay, set_min_delay) matches no timing path: its endpoints
    are named but not connected the way the SDC assumed, so the exception
    excuses nothing today and may excuse the wrong path after a rename.

Exceptions are recorded while read_sdc runs, not applied (the lint needs
only to know whether each one matches a path), then each one's
-from/-through/-to is handed to find_timing_paths with -unconstrained.

Everything is written under the workspace's log/sdc_lint/, never inside
harden/ (the tree the "harden" artifact kind hashes for freshness).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import checklib
import ttlib
from checklib import CheckError

TIMEOUT_S = 900.0
BEGIN = "SDCLINT-BEGIN"
END = "SDCLINT-END"
NO_PATH = "SDCLINT-NO-PATH"
EMPTY = "SDCLINT-EMPTY"
READ_ERROR = "SDCLINT-READ-ERROR"

EXCEPTION_CMDS = ("set_false_path", "set_multicycle_path", "set_max_delay",
                  "set_min_delay")

# set_cmd_units / set_units ... -time <unit>
_UNITS_RE = re.compile(r"^\s*(set_cmd_units|set_units)\b(.*)$")
_TIME_RE = re.compile(r"-time\s+(\{[^}]*\}|\"[^\"]*\"|\S+)")
_NS_RE = re.compile(r"^(1(\.0*)?)?\s*ns$", re.IGNORECASE)
# OpenSTA: "Warning 366: <file> line <n>, <message>" (the number is the
# message id; older builds print none)
_WARN_RE = re.compile(r"^(Warning|Error)(?:\s+\d+)?:\s*(.*)$")
_WHERE_RE = re.compile(r"^(\S+?),?\s+line\s+(\d+),?\s*(.*)$")

# LibreLane's own resolution of config.json (Config.load through a Classic
# flow object), run in the toolchain's python: every default base.sdc reads
# (IO_DELAY_CONSTRAINT, SYNTH_DRIVING_CELL, OUTPUT_CAP_LOAD, ...) comes
# from LibreLane and the PDK, never from a second, hand-typed copy here.
RESOLVE_PY = """\
import sys
from librelane.flows import Flow
cfg, pdk, pdk_root, design_dir, out = sys.argv[1:6]
flow = Flow.factory.get("Classic")(cfg, pdk=pdk, pdk_root=pdk_root,
                                   design_dir=design_dir)
open(out, "w", encoding="utf-8").write(flow.config.dumps())
"""


def _logical_lines(text: str):
    """(line number, text) per logical Tcl line: backslash-newline
    continuations joined, comments dropped."""
    buf, start = "", None
    for n, raw in enumerate(text.splitlines(), 1):
        if start is None:
            start = n
        if raw.endswith("\\"):
            buf += raw[:-1] + " "
            continue
        line, buf = buf + raw, ""
        if not line.lstrip().startswith("#"):
            yield start, line
        start = None
    if buf:
        yield start, buf


def units_findings(sdc_text: str, name: str = ttlib.HARDEN_SDC_NAME
                   ) -> list[dict]:
    """[{line, unit, msg}] for each set_cmd_units/set_units that sets a time
    unit other than ns."""
    out = []
    for n, line in _logical_lines(sdc_text):
        m = _UNITS_RE.match(line)
        if not m:
            continue
        for unit in _TIME_RE.findall(m.group(2)):
            unit = unit.strip("{}\"").strip()
            if not _NS_RE.match(unit):
                out.append({"line": n, "unit": unit, "msg": (
                    f"{name} line {n}: {m.group(1)} -time {unit} - every "
                    "number after it is read in that unit, and every "
                    "report the flow reads back (LibreLane's metrics, "
                    "spec.yaml, the gates) is in ns; write the design SDC "
                    "in ns and drop the -time option")})
    return out


def resolve_config(config_json: Path, design_dir: Path, pdk_root: Path,
                   work_dir: Path, eda: Path) -> dict:
    """harden/config.json as LibreLane resolves it (defaults, the PDK's own
    values, dir:: paths made absolute)."""
    script = work_dir / "resolve_config.py"
    out = work_dir / "resolved.json"
    script.write_text(RESOLVE_PY, encoding="utf-8")
    out.unlink(missing_ok=True)
    tree = Path(pdk_root).parent.parent
    try:
        proc = checklib.run_tool(
            [str(eda), "python", str(script), str(config_json),
             ttlib.PDK_NAME, str(pdk_root), str(design_dir), str(out)],
            cwd=str(work_dir), capture_output=True, text=True,
            encoding="utf-8", errors="replace", wall=TIMEOUT_S,
            # LibreLane evaluates the PDK's Tcl config in tkinter, which
            # needs the tree's own Tcl library (bin/eda sets it for
            # `eda librelane`, not for `eda python`)
            env={**_environ(), "TCL_LIBRARY":
                 str(tree / "usr" / "share" / "tcltk" / "tcl8.6")})
    except subprocess.TimeoutExpired as exc:
        raise CheckError(f"sdc_lint: resolving config.json "
                         f"{checklib.timeout_why(exc)}: {exc}") from exc
    if proc.returncode != 0 or not out.is_file():
        raise CheckError(
            f"sdc_lint: LibreLane could not resolve {config_json} (exit "
            f"{proc.returncode}) - fix the config it names: "
            f"{((proc.stdout or '') + (proc.stderr or ''))[-2000:]}")
    config = json.loads(out.read_text(encoding="utf-8"))
    config.pop("meta", None)
    return config


def _environ() -> dict:
    return dict(os.environ)


def synth_tcl(ws: Path, top: str, files: list[Path], liberty: Path,
              macro_models: list[Path], out_v: Path,
              slang_so: Path | None) -> str:
    """The yosys script: check_synth's flow over the RTL and the TT
    wrapper, each hard macro read as a blackbox from its `vh` model."""
    rel = [str(f.relative_to(ws)) for f in files]
    if slang_so is None:
        read = "\n".join(f"read_verilog {f}" for f in rel)
    else:
        read = f"plugin -i {slang_so}\nread_slang --top {top} {' '.join(rel)}"
    macros = "\n".join(f"read_verilog -lib {m}" for m in macro_models)
    # LibreLane keeps every macro instance (its blackbox models carry
    # keep_hierarchy and the netlist keeps them), so a macro whose outputs
    # nothing reads must survive here too, or the SDC's pins on it vanish.
    keep = "setattr -mod -set keep 1 =*" if macro_models else ""
    return f"""\
{macros}
{keep}
read_liberty -lib {liberty}
{read}
hierarchy -top {top}
synth -flatten -top {top}
dfflibmap -liberty {liberty}
abc -liberty {liberty}
delete t:$scopeinfo
clean
write_verilog -noattr {out_v}
"""


def synthesize(ws: Path, top: str, files: list[Path], liberty: Path,
               macro_models: list[Path], work_dir: Path, eda: Path,
               slang_so: Path | None = None) -> Path:
    out_v = work_dir / f"{top}.v"
    out_v.unlink(missing_ok=True)
    script = work_dir / "synth.ys"
    script.write_text(synth_tcl(ws, top, files, liberty, macro_models,
                                out_v, slang_so), encoding="utf-8")
    try:
        proc = checklib.run_tool(
            [str(eda), "yosys", "-q", "-s", str(script)], cwd=str(ws),
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", wall=TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise CheckError(f"sdc_lint: yosys {checklib.timeout_why(exc)}: "
                         f"{exc}") from exc
    if proc.returncode != 0 or not out_v.is_file():
        raise CheckError(
            f"sdc_lint: yosys could not synthesise the TT wrapper {top} to "
            f"read the SDC against (exit {proc.returncode}) - run the synth "
            f"gate and fix what it reports: "
            f"{((proc.stdout or '') + (proc.stderr or ''))[-2000:]}")
    return out_v


# Each exception command is replaced while read_sdc runs: the call is
# recorded (its options, objects kept as they were evaluated) and not
# applied. The -from/-through/-to family is what selects paths.
EXCEPTION_TCL = """\
set ::sdclint_exc {}
proc ::sdclint_record {cmd args} {
    set where ""
    for {set lvl [info frame]} {$lvl > 0} {incr lvl -1} {
        set f [info frame $lvl]
        if {[dict exists $f file] && [dict exists $f line]
                && [file tail [dict get $f file]] eq "%(design)s"} {
            set where [dict get $f line]
            break
        }
    }
    lappend ::sdclint_exc [list $cmd $where $args]
    return ""
}
foreach c {%(cmds)s} {
    proc $c {args} "::sdclint_record $c {*}\\$args"
}
"""

CHECK_TCL = """\
set ::sdclint_keys {-from -rise_from -fall_from -to -rise_to -fall_to \
                    -through -rise_through -fall_through}
foreach e $::sdclint_exc {
    lassign $e cmd where opts
    set sel {}
    set empty 0
    for {set i 0} {$i < [llength $opts]} {incr i} {
        set o [lindex $opts $i]
        if {$o eq "-comment"} { incr i; continue }
        if {[lsearch -exact $::sdclint_keys $o] >= 0} {
            incr i
            set v [lindex $opts $i]
            if {[llength $v] == 0} { set empty 1 }
            lappend sel $o $v
        }
    }
    if {$empty} {
        puts "%(empty)s $cmd line=$where"
        continue
    }
    if {[catch {set paths [find_timing_paths {*}$sel -unconstrained \
                -path_delay min_max -group_path_count 1]} err]} {
        puts "%(empty)s $cmd line=$where $err"
        continue
    }
    if {[llength $paths] == 0} {
        puts "%(no_path)s $cmd line=$where"
    }
}
"""


def sta_tcl(netlist: Path, top: str, liberties: list[Path], config: dict,
            flow_sdc: Path, corner: str, scripts_dir: Path,
            env_line, tcl_escape, compat: str = "") -> str:
    env = [env_line(k, v) for k, v in config.items()]
    env = [e for e in env if e]
    design = ttlib.HARDEN_SDC_NAME
    return (
        "".join(f"read_liberty {lib}\n" for lib in liberties)
        + f"read_verilog {netlist}\nlink_design {top}\n"
        + "\n".join(env) + "\n"
        + f"set ::env(SCRIPTS_DIR) {tcl_escape(str(scripts_dir))}\n"
        + f"set ::env(DESIGN_DIR) {tcl_escape(str(flow_sdc.parent))}\n"
        + f"set ::env(_SDC_IN) {tcl_escape(str(flow_sdc))}\n"
        + "set ::env(OPENLANE_SDC_IDEAL_CLOCKS) 0\n"
        + f"set ::env(_CURRENT_CORNER_NAME) {tcl_escape(corner)}\n"
        + compat
        + EXCEPTION_TCL % {"design": design, "cmds": " ".join(EXCEPTION_CMDS)}
        + f'puts "{BEGIN}"\n'
        + f"if {{[catch {{read_sdc {tcl_escape(str(flow_sdc))}}} err]}} "
          f'{{ puts "{READ_ERROR} $err" }}\n'
        + f'puts "{END}"\n'
        + CHECK_TCL % {"empty": EMPTY, "no_path": NO_PATH}
        + "exit\n")


def parse_sta(output: str) -> tuple[list[dict], bool]:
    """(findings, complete): one {what, where, line, msg} per Warning or
    Error read_sdc printed, per error read_sdc raised, and per exception
    that matched no path. `complete` is False when the markers are
    missing (sta died before or inside read_sdc)."""
    found = []
    lines = output.splitlines()
    try:
        b = lines.index(BEGIN)
        e = lines.index(END, b)
    except ValueError:
        return [], False
    for line in lines[b + 1:e]:
        m = _WARN_RE.match(line.strip())
        if m:
            text = m.group(2)
            w = _WHERE_RE.match(text)
            where, n = (Path(w.group(1)).name, int(w.group(2))) if w else (None, None)
            found.append({"what": m.group(1).lower(), "file": where,
                          "line": n, "msg": (
                              f"read_sdc: {line.strip()} - OpenSTA drops "
                              "that constraint and harden would sign off "
                              "without it; name a port, pin or net the "
                              "synthesised TT wrapper has (log/sdc_lint/)")})
        elif line.startswith(READ_ERROR):
            found.append({"what": "read_error", "file": None, "line": None,
                          "msg": "read_sdc stopped: "
                                 + line[len(READ_ERROR):].strip()})
    for line in lines[e + 1:]:
        for tag, what in ((NO_PATH, "no_path"), (EMPTY, "empty")):
            if line.startswith(tag + " "):
                parts = line[len(tag) + 1:].split(None, 2)
                cmd = parts[0] if parts else "?"
                n = None
                if len(parts) > 1 and parts[1].startswith("line="):
                    n = int(parts[1][5:]) if parts[1][5:].isdigit() else None
                extra = parts[2] if len(parts) > 2 else ""
                where = f"{ttlib.HARDEN_SDC_NAME} line {n}" if n else ttlib.HARDEN_SDC_NAME
                msg = (f"{where}: {cmd} matches no timing path"
                       if what == "no_path" else
                       f"{where}: {cmd} names no object for one of its "
                       f"-from/-through/-to {extra}".rstrip())
                found.append({"what": what, "file": ttlib.HARDEN_SDC_NAME,
                              "line": n, "msg": msg})
    return found, True


def run_sta(tcl: str, work_dir: Path, eda: Path) -> str:
    path = work_dir / "lint.tcl"
    path.write_text(tcl, encoding="utf-8")
    try:
        proc = checklib.run_tool(
            [str(eda), "sta", "-no_init", "-exit", str(path)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", wall=TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise CheckError(f"sdc_lint: eda sta {checklib.timeout_why(exc)}: "
                         f"{exc}") from exc
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    (work_dir / "lint.log").write_text(output, encoding="utf-8")
    return output
