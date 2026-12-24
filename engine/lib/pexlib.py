"""pexlib - a second extractor's read of a hardened block's critical nets
(issue #77).

LibreLane's SPEF comes from OpenRCX alone, and every timing number the
flow signs off rests on it. pexlib extracts the same routed DEF again with
magic (flattened, with the standard-cell LEF so cell pins are metal too)
and compares each named net's total capacitance and resistance with the
SPEF's:

  - C: the SPEF's *D_NET total (ground plus coupling) against the sum of
    every capacitor magic's ext2spice netlist hangs on the net (ground and
    coupling alike, so both totals count a coupling cap once per side).
  - R: the sum of the SPEF's *RES segments against magic's lumped
    resistance - each metal resistclass's area and perimeter in the .ext
    node line as squares, (P/2)^2/A, at the class's sheet resistance -
    plus the net's DEF vias at the tech LEF's per-cut RESISTANCE (magic's
    lumped figure has no vias; OpenRCX's -lef_res counts them).

What the two figures mean against each other (issue #395): a 2D field
solve of gf180's wires (fieldsolve2d) is the reference. magic's PDK
sidewall rules carry about half the solver's coupling, so pexlib loads a
copy of the tech with the sidewall rules fitted to the solver
(reference/magic_sidewall_cal.yaml, calibrate_magic_sidewall.py); that
magic reads the M1-M5 wire fixtures within 10 % of the solver, OpenRCX
1 % to 25 % above it. On a routed block magic still reads each net above
OpenRCX by what sits inside the cells it connects (issue #581): the
flattened extraction counts every capacitor on the cell-pin metal - to
the cell's own other pins, its rails and well, the substrate - which
OpenRCX never extracts and the liberty's pin capacitance already holds.
That is a property of the cell, up to 3.5 fF on an x4 cell's output, so
a flat figure per pin cannot cover it: on riscv three short nets on x4
cells read 2.5x to 3.7x OpenRCX less counter8's 0.4 fF a pin. pexlib
extracts each cell master on the critical nets on its own with the same
magic (cell_pin_c()) and takes the net's sum over its cell pins
(net_cell_c()) off magic's figure, then C_PIN_FF per pin (the pins from
the SPEF's *CONN) for the via landings: counter8's median of what is
left, 0.02 fF a pin (-0.09 to 0.08 over its 57 nets; riscv's 8535 nets
0.09, -0.10 to 0.27). A net is then a C mismatch when the two differ
past both C_TOL - the larger figure over the smaller, either way round -
and C_FLOOR_FF. On counter8 no net is flagged, and scaling OpenRCX's C
by 0.5, 1.5 or 2 flags 26, 15 and 29 of its 29 nets of 2 fF or more; on
riscv 32 of 8535 nets are flagged, against 1324 with the flat 0.4 fF.
R is a mismatch past both R_TOL and R_FLOOR_OHM, the same way, with the
same in-cell correction (issue #625): flattened, a cell's pin metal is
part of the net's node, so magic's lumped R counts the whole pin finger,
which OpenRCX (from the pin's access point) never extracts. An x4 cell's
output finger is about 10 ohm of Metal1: on hive-demo's `_0325_`
(aoi211_4 ZN to oai21_4 A1, Metal2/Metal3 and four vias, no Metal1
wire) magic read 36.7 ohm against OpenRCX's 23.2, all 12.7 ohm of
its Metal1 being the two pins (10.1 + 2.6 ohm extracted alone); less
them, 24.0 ohm, x1.03. cell_pin_r() reads each master's own .ext from
the same per-cell extraction and net_cell_c() sums it over the net's
pins.
"""
from __future__ import annotations

import math
import re
import shlex
import statistics
import subprocess
from pathlib import Path

import yaml
import yamlio

SIDEWALL_CAL = (Path(__file__).resolve().parents[1] / "reference"
                / "magic_sidewall_cal.yaml")
# a C mismatch: magic (less its in-cell pin C and C_PIN_FF per pin) and
# OpenRCX apart by more than C_TOL of the smaller figure and by more than
# C_FLOOR_FF
C_TOL = 0.50
C_FLOOR_FF = 1.0      # a few ps at the weakest cell's drive
# magic's offset over OpenRCX per pin once the in-cell C is off (pexlib's
# docstring): counter8's median, 0.02 fF; its spread, -0.09 to 0.08, is
# what C_TOL and C_FLOOR_FF still have to cover on a short net
C_PIN_FF = 0.02
R_TOL = 0.40          # ... and an R mismatch past both of these
R_FLOOR_OHM = 10.0
# magic's resistclasses are in milliohms per square; the routing metals sit
# far below 1 ohm/sq, poly, diffusion and wells far above. Only metal is
# routed, and only routed metal is in OpenRCX's figure.
METAL_RS_MAX_MOHM = 1000
CRIT_NETS = 20
CRIT_MARK = "chipflow_xc_path"
CRIT_BEGIN = "chipflow_xc_begin"
CRIT_END = "chipflow_xc_end"
_SI = {"f": 1.0, "p": 1e3, "a": 1e-3, "n": 1e6, "u": 1e9}


class PexError(Exception):
    """The cross-check could not be made (a tool failed, a file is
    missing or unreadable): the caller refuses, never passes."""


# ----------------------------------------------------------------- STA side

def critical_paths_tcl(paths: int = CRIT_NETS) -> str:
    """OpenSTA Tcl printing, per setup and hold path (worst first, one per
    endpoint), its slack and the nets its pins sit on. A top-level port's
    pin has no net object, so the port's own name stands for its net."""
    return (
        f'puts "{CRIT_BEGIN}"\n'
        "set xc_rr $::sta_recovery_removal_checks_enabled\n"
        "set sta_recovery_removal_checks_enabled 0\n"
        "foreach xc_side {max min} {\n"
        "  foreach xc_pe [find_timing_paths -path_delay $xc_side "
        f"-sort_by_slack -group_path_count {paths} -endpoint_path_count 1] {{\n"
        "    set xc_nets {}\n"
        "    foreach xc_pt [get_property $xc_pe points] {\n"
        "      set xc_p [get_property $xc_pt pin]\n"
        "      set xc_n [get_nets -quiet -of_objects $xc_p]\n"
        '      if {$xc_n ne "NULL" && $xc_n ne ""} {\n'
        "        lappend xc_nets [get_full_name $xc_n]\n"
        "      } else {\n"
        "        lappend xc_nets [get_full_name $xc_p]\n"
        "      }\n"
        "    }\n"
        f'    puts "{CRIT_MARK} $xc_side [get_property $xc_pe slack] '
        '[lsort -unique $xc_nets]"\n'
        "  }\n"
        "}\n"
        "set sta_recovery_removal_checks_enabled $xc_rr\n"
        f'puts "{CRIT_END}"\n')


_CRIT_RE = re.compile(rf"^{CRIT_MARK} (max|min) (\S+) ?(.*?)\s*$", re.M)
_TCL_WORD = re.compile(r"\{([^}]*)\}|(\S+)")


def parse_critical_paths(output: str) -> list[tuple[str, float, list[str]]]:
    """The critical_paths_tcl() section: [(side, slack, nets)]."""
    _, sep, rest = output.partition(CRIT_BEGIN)
    body, end, _ = rest.partition(CRIT_END)
    if not sep or not end:
        raise PexError(f"no {CRIT_BEGIN} ... {CRIT_END} section (the "
                       "critical-path listing did not finish)")
    out = []
    for side, slack, words in _CRIT_RE.findall(body):
        try:
            s = float(slack)
        except ValueError:
            s = math.inf
        nets = [a or b for a, b in _TCL_WORD.findall(words)]
        out.append((side, s, nets))
    return out


def critical_nets(paths, n: int = CRIT_NETS) -> list[tuple[str, float, str]]:
    """The n nets on the worst paths as (net, slack, side): setup and hold
    ranked each against its own paths and taken in turn, so hold's small
    slacks do not crowd every setup path out. A net is at the worst slack
    of any path through it on its side, and named once."""
    per: dict[str, dict[str, float]] = {"max": {}, "min": {}}
    for side, slack, nets in paths:
        if not math.isfinite(slack) or side not in per:
            continue
        for net in nets:
            net = unescape(net)
            if slack < per[side].get(net, math.inf):
                per[side][net] = slack
    ranked = {side: sorted(d.items(), key=lambda kv: (kv[1], kv[0]))
              for side, d in per.items()}
    out: list[tuple[str, float, str]] = []
    seen: set[str] = set()
    cursor = {"max": 0, "min": 0}
    while len(out) < n and any(cursor[k] < len(ranked[k]) for k in cursor):
        for side in ("max", "min"):
            while cursor[side] < len(ranked[side]):
                net, slack = ranked[side][cursor[side]]
                cursor[side] += 1
                if net not in seen:
                    seen.add(net)
                    out.append((net, slack,
                                "setup" if side == "max" else "hold"))
                    break
            if len(out) >= n:
                break
    return out


def unescape(name: str) -> str:
    return name.replace("\\", "")


# ---------------------------------------------------------------- SPEF side

_UNIT_RE = re.compile(r"^\*([CR])_UNIT\s+([0-9.eE+-]+)\s+(\S+)", re.M)
_C_UNITS = {"FF": 1.0, "PF": 1e3, "NF": 1e6, "UF": 1e9}
_R_UNITS = {"OHM": 1.0, "KOHM": 1e3, "MOHM": 1e6}


def parse_spef(text: str) -> dict[str, dict]:
    """{net: {"c_ff": total C, "r_ohm": sum of *RES segments, "pins":
    *CONN entries}} from a SPEF, names through its *NAME_MAP and with
    escapes dropped."""
    units = {"C": 1e3, "R": 1.0}   # the SPEF default would be PF / OHM
    for kind, mult, unit in _UNIT_RE.findall(text):
        table = _C_UNITS if kind == "C" else _R_UNITS
        if unit.upper() not in table:
            raise PexError(f"SPEF *{kind}_UNIT {unit!r} is not one pexlib "
                           "reads")
        units[kind] = float(mult) * table[unit.upper()]
    names: dict[str, str] = {}
    nets: dict[str, dict] = {}
    cur = None
    section = None
    for line in text.splitlines():
        t = line.split()
        if not t:
            continue
        head = t[0]
        if head == "*NAME_MAP":
            section = "map"
            continue
        if section == "map" and len(t) == 2 and re.fullmatch(r"\*\d+", head):
            names[head] = t[1]
            continue
        if head == "*D_NET" and len(t) >= 3:
            cur = unescape(names.get(t[1], t[1]))
            nets[cur] = {"c_ff": float(t[2]) * units["C"], "r_ohm": 0.0,
                         "pins": 0}
            section = None
            continue
        if head in ("*P", "*I"):
            if section == "*CONN" and cur:
                nets[cur]["pins"] += 1
            continue                    # a *CONN entry
        if head == "*N":
            continue                    # a node position
        if head.startswith("*") and not re.fullmatch(r"\*\d+", head):
            # *CONN, *CAP, *RES, *INDUC, *END, *PORTS, a header keyword:
            # only *RES lines are R, and any header closes the name map
            section = head
            if head == "*END":
                cur = None
            continue
        if section == "*RES" and cur and len(t) >= 4:
            nets[cur]["r_ohm"] += float(t[3]) * units["R"]
    if not nets:
        raise PexError("the SPEF has no *D_NET")
    return nets


# --------------------------------------------------------------- magic side

def load_sidewall_cal(path: Path = SIDEWALL_CAL) -> dict:
    """{layer: {c, offset, pdk_c, pdk_offset}} from the calibration file."""
    try:
        data = yamlio.safe_load(Path(path).read_text(encoding="utf-8"))
        cal = data["sidewall"]
        for layer, v in cal.items():
            for key in ("c", "offset", "pdk_c", "pdk_offset"):
                float(v[key])
    except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
        raise PexError(f"cannot read the sidewall calibration {path}: "
                       f"{exc}") from exc
    return cal


def read_tech(pdk_tech: Path) -> str:
    """The whole text of a magic tech file, its `include` parts inlined
    (layoutlib.read_magic_tech): the copy calibrated_tech() writes is loaded
    from the work dir, where magic would not find the parts."""
    import layoutlib  # stdlib only; imported here to keep pexlib's own light
    try:
        return layoutlib.read_magic_tech(pdk_tech)
    except layoutlib.LayoutError as exc:
        raise PexError(f"the PDK's magic tech: {exc}") from exc


def calibrated_tech(pdk_tech: Path, out: Path, cal: dict | None = None):
    """Write to `out` a copy of the PDK's magic tech whose first (nominal)
    `defaultsidewall allmN metalN c off` line per calibrated layer carries
    the calibration's c and off (#395: magic applies about half the rule's
    coupling). A line whose PDK figures are not the ones the calibration
    was fitted from is a refusal: the PDK moved under it. A split tech is
    written whole (read_tech)."""
    cal = load_sidewall_cal() if cal is None else cal
    text = read_tech(pdk_tech)
    for layer, v in cal.items():
        n = re.fullmatch(r"Metal(\d)", layer)
        if not n:
            raise PexError(f"sidewall calibration names {layer!r}, not a "
                           "MetalN layer")
        i = n.group(1)
        rule = re.compile(rf"^(\s*defaultsidewall\s+allm{i}\s+metal{i}\s+)"
                          r"(\S+)\s+(\S+)", re.M)
        m = rule.search(text)
        if not m:
            raise PexError(f"{pdk_tech} has no `defaultsidewall allm{i} "
                           f"metal{i}` line to calibrate")
        if (abs(float(m.group(2)) - float(v["pdk_c"])) > 1e-6
                or abs(float(m.group(3)) - float(v["pdk_offset"])) > 1e-6):
            raise PexError(
                f"{pdk_tech}'s {layer} sidewall rule reads {m.group(2)} "
                f"{m.group(3)}, not the {v['pdk_c']} {v['pdk_offset']} the "
                f"calibration in {SIDEWALL_CAL.name} was fitted from - "
                "re-run engine/scripts/calibrate_magic_sidewall.py")
        text = (text[:m.start()] + m.group(1)
                + f"{float(v['c']):g} {float(v['offset']):g}" + text[m.end():])
    out = Path(out)
    out.write_text(text, encoding="utf-8")
    return out


def magic_script(tech_lef: Path, lefs: list[Path], def_path: Path,
                 top: str, out_name: str = "flat",
                 tech: Path | None = None,
                 cells: list[str] | None = None) -> str:
    """magic Tcl that reads the routed DEF over the LEFs, flattens it (a
    hierarchical extraction leaves each cell's pin metal in the cell,
    off the net) and writes one ext2spice netlist with every capacitor.
    No `extract do resistance`: since magic 8.3.597 that builds a full
    resistor network for every node, the chip-wide power nets with them
    (a riscv-sized die stalls past the timeout on VGND alone, #579), and
    nothing here reads it - parse_ext_r() takes R from each node's area
    and perimeter in the .ext, which magic writes either way.
    With `tech`, that magic tech (calibrated_tech()'s copy) is loaded over
    the PDK's first. With `cells`, each of those cell LEF masters is then
    extracted on its own too, to cells/<master>.spice: what magic puts on
    each pin inside the cell (cell_pin_c())."""
    lines = [f"tech load {_q(tech)}"] if tech else []
    lines += [f"lef read {_q(tech_lef)}"]
    lines += [f"lef read {_q(p)}" for p in lefs]
    lines += [
        f"def read {_q(def_path)} -noblockage -labels",
        f"load {_q(top)}",
        f"flatten {out_name}",
        f"load {out_name}",
        "select top cell",
        "extract do capacitance",
        "extract do coupling",
        "extract all",
        "ext2spice cthresh 0",
        "ext2spice rthresh 0",
        f"ext2spice -o {out_name}.spice",
    ]
    for cell in cells or []:
        lines += [f"load {_q(cell)}", "select top cell", "extract all",
                  f"ext2spice -o {_q('cells/' + cell + '.spice')}"]
    lines += ["quit -noprompt"]
    return "\n".join(lines) + "\n"


def _q(p) -> str:
    s = str(p)
    if re.fullmatch(r"[\w@%+=:,./-]+", s):
        return s
    return "{" + s + "}"


def _si(value: str) -> float:
    """A spice capacitance in fF ("1.2f", "0.3p", "45a", or bare farads)."""
    v = value.lower()
    if v and v[-1] in _SI:
        return float(v[:-1]) * _SI[v[-1]]
    return float(v) * 1e15


def parse_spice_caps(text: str) -> dict[str, float]:
    """{node: fF}: every C line's value added to both of its nodes."""
    caps: dict[str, float] = {}
    for line in text.splitlines():
        t = line.split()
        if len(t) >= 4 and t[0][:1] in "Cc" and not t[0].startswith("*"):
            try:
                v = _si(t[3])
            except ValueError:
                continue
            for node in (t[1], t[2]):
                caps[node] = caps.get(node, 0.0) + v
    return caps


def parse_ext_r(text: str) -> dict[str, float]:
    """{node: ohm}: each node's metal as squares, (P/2)^2/A per
    resistclass, at the class's sheet resistance (a wire's length over its
    width; the .ext scale cancels)."""
    classes = None
    out: dict[str, float] = {}
    for line in text.splitlines():
        if line.startswith("resistclasses"):
            classes = [float(x) for x in line.split()[1:]]
        elif line.startswith("node "):
            if classes is None:
                raise PexError("magic's .ext has node lines before its "
                               "resistclasses line")
            t = shlex.split(line)
            vals = [float(x) for x in t[7:7 + 2 * len(classes)]]
            r = 0.0
            for i, rs in enumerate(classes):
                if 2 * i + 1 >= len(vals) or rs >= METAL_RS_MAX_MOHM:
                    continue
                a, p = vals[2 * i], vals[2 * i + 1]
                if a > 0:
                    r += rs / 1000.0 * (p / 2.0) ** 2 / a
            out[t[1]] = r
    return out


# ------------------------------------------------------------------ DEF vias

_LEF_BLOCK = re.compile(r"^\s*(LAYER|VIA)\s+(\S+)(.*?)^\s*END\s+\2\b",
                        re.M | re.S)


def lef_via_r(tech_lef_text: str) -> tuple[dict[str, float], dict[str, float]]:
    """(via name -> ohm, cut layer name -> ohm per cut) from a tech LEF."""
    vias: dict[str, float] = {}
    cuts: dict[str, float] = {}
    for kind, name, body in _LEF_BLOCK.findall(tech_lef_text):
        m = re.search(r"^\s*RESISTANCE\s+([0-9.eE+-]+)\s*;", body, re.M)
        if not m:
            continue
        if kind == "VIA":
            vias[name] = float(m.group(1))
        elif re.search(r"^\s*TYPE\s+CUT\s*;", body, re.M):
            cuts[name] = float(m.group(1))
    return vias, cuts


def def_via_r(def_text: str, vias: dict[str, float],
              cuts: dict[str, float]) -> dict[str, float]:
    """{net: ohm of its routed vias}: a tech-LEF via at its RESISTANCE, a
    DEF-generated via (VIAS section, VIARULE ... ROWCOL r c) at its cut
    layer's per-cut resistance over its r x c cuts in parallel."""
    known = dict(vias)
    vsec = re.search(r"^VIAS\b.*?^END VIAS", def_text, re.M | re.S)
    if vsec:
        for blk in vsec.group(0).split(";"):
            m = re.search(r"^\s*-\s+(\S+)", blk, re.M)
            if not m:
                continue
            layers = re.search(r"\+\s*LAYERS\s+(\S+)\s+(\S+)\s+(\S+)", blk)
            rowcol = re.search(r"\+\s*ROWCOL\s+(\d+)\s+(\d+)", blk)
            if layers and layers.group(2) in cuts:
                n = (int(rowcol.group(1)) * int(rowcol.group(2))
                     if rowcol else 1)
                known[m.group(1)] = cuts[layers.group(2)] / max(n, 1)
    nsec = re.search(r"^NETS\b.*?^END NETS", def_text, re.M | re.S)
    out: dict[str, float] = {}
    if not nsec or not known:
        return out
    word = re.compile(r"[\w\[\]$/.\\-]+")
    for blk in nsec.group(0).split(";"):
        m = re.search(r"^\s*-\s+(\S+)", blk, re.M)
        if not m:
            continue
        out[unescape(m.group(1))] = sum(
            known.get(w, 0.0) for w in word.findall(blk) if w in known)
    return out


# ------------------------------------------------------------ cell pins

def def_net_pins(def_text: str) -> tuple[dict[str, str],
                                          dict[str, list[tuple[str, str]]]]:
    """({instance: cell master} from COMPONENTS, {net: [(instance, pin)]}
    from NETS - a net's connection list, ports (`( PIN x )`) left out),
    names unescaped."""
    csec = re.search(r"^COMPONENTS\b.*?^END COMPONENTS", def_text,
                     re.M | re.S)
    masters = {unescape(i): m for i, m in re.findall(
        r"^\s*-\s+(\S+)\s+(\S+)", csec.group(0) if csec else "", re.M)}
    nsec = re.search(r"^NETS\b.*?^END NETS", def_text, re.M | re.S)
    conn: dict[str, list[tuple[str, str]]] = {}
    pair = re.compile(r"\(\s*(\S+)\s+(\S+)\s*\)")
    for blk in (nsec.group(0) if nsec else "").split(";"):
        m = re.search(r"^\s*-\s+(\S+)", blk, re.M)
        if not m:
            continue
        # the connection list ends where the routing (+ ROUTED ...) starts
        head = blk[m.end():].split("+", 1)[0]
        conn[unescape(m.group(1))] = [(unescape(i), pin) for i, pin
                                      in pair.findall(head) if i != "PIN"]
    return masters, conn


def cell_pin_c(cell_spice: dict[str, str]) -> dict[str, dict[str, float]]:
    """{master: {pin: fF}} from each master's own ext2spice netlist: every
    capacitor magic hangs on the pin inside the cell - to the cell's other
    pins, its rails and well, its obstructions and the substrate."""
    return {m: parse_spice_caps(text) for m, text in cell_spice.items()}


def net_cell_c(masters: dict[str, str],
               conn: dict[str, list[tuple[str, str]]],
               pin_c: dict[str, dict[str, float]]) -> dict[str, float]:
    """{net: the sum of cell_pin_c() over the cell pins it connects}. A
    pin with no figure counts 0, so magic reads that net high: a false
    alarm, never a hidden mismatch."""
    return {net: sum(pin_c.get(masters.get(i, ""), {}).get(p, 0.0)
                     for i, p in pins)
            for net, pins in conn.items()}


def cell_pin_r(work_dir: Path,
               cells: list[str]) -> dict[str, dict[str, float]]:
    """{master: {pin: ohm}}: parse_ext_r() of the .ext magic writes for
    each master extracted on its own (extract(..., cells=...)), the R of
    its pin metal inside the cell (#625). A master with no .ext has no
    figure: net_cell_c() then counts 0, so magic reads that net high - a
    false alarm, never a hidden mismatch."""
    out: dict[str, dict[str, float]] = {}
    for c in cells:
        f = Path(work_dir) / f"{c}.ext"
        if f.is_file():
            out[c] = parse_ext_r(f.read_text(encoding="utf-8",
                                             errors="replace"))
    return out


# ---------------------------------------------------------------- comparison

def _ratio(a: float, b: float) -> float | None:
    return round(a / b, 4) if b > 0 else None


def _off(a: float, b: float, tol: float, floor: float) -> bool:
    """Apart by more than the floor and by more than tol of the smaller
    figure, whichever of the two is the larger: an extraction that reads
    high is caught as soon as one that reads low."""
    lo, hi = sorted((a, b))
    return hi - lo > floor and hi > (1 + tol) * lo


def compare(nets, spef: dict[str, dict],
            magic_c: dict[str, float], magic_r: dict[str, float],
            via_r: dict[str, float],
            cell_c: dict[str, float] | None = None,
            cell_r: dict[str, float] | None = None) -> dict:
    """Per-net magic/OpenRCX ratios for the named nets ((net, slack) or
    (net, slack, side)) and what is out of tolerance. A net either
    extractor has no figure for is `unmatched`. magic keeps a DEF name's
    escapes (`cnt\\[3\\]`); OpenSTA and the SPEF side drop them, so
    magic's names are unescaped here. C is judged with the net's in-cell
    pin C (cell_c, net_cell_c()) and C_PIN_FF per pin off magic's figure,
    R with the net's in-cell pin R (cell_r, net_cell_c() over
    cell_pin_r()) off magic's lumped figure before the vias go on."""
    magic_c = {unescape(k): v for k, v in magic_c.items()}
    magic_r = {unescape(k): v for k, v in magic_r.items()}
    cell_c = cell_c or {}
    cell_r = cell_r or {}
    rows, unmatched = [], []
    for name, slack, *side in nets:
        s = spef.get(name)
        if s is None or name not in magic_c:
            unmatched.append(name)
            continue
        mc = magic_c[name]
        pins = s.get("pins", 0)
        in_cell = cell_c.get(name, 0.0)
        mc_adj = max(mc - in_cell - C_PIN_FF * pins, 0.0)
        mr = magic_r.get(name, 0.0) + via_r.get(name, 0.0)
        in_cell_r = cell_r.get(name, 0.0)
        mr_adj = (max(magic_r.get(name, 0.0) - in_cell_r, 0.0)
                  + via_r.get(name, 0.0))
        row = {"net": name, "slack_ns": round(slack, 4),
               "rcx_c_ff": round(s["c_ff"], 4), "magic_c_ff": round(mc, 4),
               "c_ratio": _ratio(mc, s["c_ff"]), "pins": pins,
               "magic_in_cell_c_ff": round(in_cell, 4),
               "magic_c_less_pins_ff": round(mc_adj, 4),
               "c_ratio_less_pins": _ratio(mc_adj, s["c_ff"]),
               "rcx_r_ohm": round(s["r_ohm"], 3), "magic_r_ohm": round(mr, 3),
               "r_ratio": _ratio(mr, s["r_ohm"]),
               "magic_in_cell_r_ohm": round(in_cell_r, 3),
               "magic_r_less_pins_ohm": round(mr_adj, 3),
               "r_ratio_less_pins": _ratio(mr_adj, s["r_ohm"])}
        if side:
            row["side"] = side[0]
        row["c_mismatch"] = _off(mc_adj, s["c_ff"], C_TOL, C_FLOOR_FF)
        row["r_mismatch"] = _off(mr_adj, s["r_ohm"], R_TOL,
                                 R_FLOOR_OHM)
        rows.append(row)
    return {"nets": rows, "unmatched": unmatched,
            "c": _summary(rows, "c_ratio"), "r": _summary(rows, "r_ratio"),
            "thresholds": {"c_tol": C_TOL, "r_tol": R_TOL,
                           "c_floor_ff": C_FLOOR_FF,
                           "c_pin_ff": C_PIN_FF,
                           "r_floor_ohm": R_FLOOR_OHM}}


def _summary(rows, key) -> dict:
    vals = [(r[key], r["net"]) for r in rows if r[key] is not None]
    if not vals:
        return {"median": None, "worst": None, "worst_net": None}
    worst = max(vals, key=lambda v: abs(math.log(v[0])) if v[0] > 0
                else math.inf)
    return {"median": round(statistics.median(v for v, _ in vals), 4),
            "worst": worst[0], "worst_net": worst[1]}


# ----------------------------------------------------------------------- run

def extract(eda_bin: Path, run_tool, tech_lef: Path, lefs: list[Path],
            def_path: Path, top: str, work_dir: Path, wall: float,
            magic_tech: Path | None = None, cal: dict | None = None,
            cells: list[str] | None = None):
    """Run magic on the DEF in work_dir: (C by node, lumped R by node),
    and with `cells` (cell LEF masters) a third, cell_pin_c() of each.
    run_tool is checklib.run_tool (a test fakes it). With magic_tech (the
    PDK's magic tech file) magic extracts with calibrated_tech()'s copy of
    it, at `cal`'s figures (the calibration file's when None)."""
    for label, p in [("tech LEF", tech_lef), ("DEF", def_path)] + [
            ("cell LEF", p) for p in lefs]:
        if not Path(p).is_file():
            raise PexError(f"no {label} at {p}")
    work_dir.mkdir(parents=True, exist_ok=True)
    for stale in ["flat.spice", "flat.ext"] + [f"{c}.ext"
                                               for c in cells or []]:
        (work_dir / stale).unlink(missing_ok=True)
    cell_dir = work_dir / "cells"
    if cells:
        cell_dir.mkdir(exist_ok=True)
        for old in cell_dir.glob("*.spice"):
            old.unlink()
    tech = None
    if magic_tech is not None:
        tech = calibrated_tech(magic_tech, work_dir / "calibrated.tech", cal)
    script = work_dir / "xcheck.tcl"
    script.write_text(magic_script(tech_lef, lefs, def_path, top,
                                   tech=tech, cells=cells),
                      encoding="utf-8")
    try:
        proc = run_tool([str(eda_bin), "magic", "-noconsole", "-dnull",
                         str(script)], wall=wall, cwd=str(work_dir),
                        stdin=subprocess.DEVNULL, capture_output=True,
                        text=True, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired as exc:
        raise PexError(f"eda magic timed out or stalled: {exc}") from exc
    log = (proc.stdout or "") + "\n" + (proc.stderr or "")
    (work_dir / "magic.log").write_text(log, encoding="utf-8")
    spice, ext = work_dir / "flat.spice", work_dir / "flat.ext"
    if not spice.is_file() or not ext.is_file():
        raise PexError(f"eda magic (exit {proc.returncode}) wrote no "
                       f"flat.spice/flat.ext: {log[-1500:]}")
    caps = parse_spice_caps(spice.read_text(encoding="utf-8",
                                            errors="replace"))
    res = parse_ext_r(ext.read_text(encoding="utf-8", errors="replace"))
    if not caps:
        raise PexError(f"magic's netlist {spice} has no capacitor - "
                       "the extraction did not run with capacitance on")
    if cells is None:
        return caps, res
    missing = [c for c in cells if not (cell_dir / f"{c}.spice").is_file()]
    if missing:
        raise PexError(f"eda magic wrote no netlist for {len(missing)} "
                       f"cell master(s) ({', '.join(missing[:5])}): "
                       f"{log[-1500:]}")
    return caps, res, cell_pin_c({
        c: (cell_dir / f"{c}.spice").read_text(encoding="utf-8",
                                               errors="replace")
        for c in cells})
