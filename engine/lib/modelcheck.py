"""modelcheck.py - the pure half of the cosim gate's model comparison (#107).

A cosim bench whose analog side is an ideal model proves the top against the
model, not against the cell that ships. This module holds what compares the
two: the `model_check` declaration in tb/cosim_bench.json, the subcircuit
each run puts behind the bench, and the comparison. No simulator here:
engine/scripts/check_cosim.py runs what this builds.

One bench in tb/ drives a subcircuit called `model_check_dut`, whose pins are
the model's ports in the model's order. It is run on the model and on the
cell, and each declared measure must agree within its tolerance. It is then
run on the model with one port at a time cut off: a port whose loss moves no
declared measure is one the bench cannot see a difference on, and a measure no
cut moves far beyond its allowance is one the comparison cannot fail on.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

import netlistlib
from checklib import CheckError

DUT = "model_check_dut"
CONFIG_KEYS = {"bench", "cell", "model", "pins", "tolerance",
               "unchecked_ports"}
TOLERANCE_KEYS = {"pct", "of"}
# A model further than this from its cell is not a model of it, whatever the
# bench declares.
MAX_PCT = 10.0
# percent: how much of the furthest move any cut makes an allowance may be. A
# measure a cut sends to zero moves by its own value, so MAX_PCT of itself fits.
LOOSE_PCT = 20.0
# where `pins` may tie a cell pin the model has no port for
GROUND, OPEN, SUPPLY = "0", "open", "supply"
# ohm to ground on both sides of a cut port, so neither node floats
CUT_OHM = "1e12"
# engine errors that say the circuit itself could not be solved: a cut that
# ends in one did change the circuit. Any other error is a run that did not
# happen.
NOT_SOLVED = {"singular_matrix", "source_stepping_failed",
              "timestep_too_small", "convergence_trouble",
              "too_many_iterations", "gmin_stepping_failed"}


def _names(raw, where: str, what: str) -> dict:
    if not isinstance(raw, dict) or not all(
            isinstance(k, str) and k.strip() and isinstance(v, str)
            and v.strip() for k, v in raw.items()):
        raise CheckError(f"{where}: 'model_check.{what}' must map names to "
                         "non-empty strings")
    return dict(raw)


def _tolerance(raw, where: str) -> dict:
    if not isinstance(raw, dict) or not raw:
        raise CheckError(f"{where}: 'model_check.tolerance' must map at "
                         "least one measure to {pct: N}")
    out = {}
    for name, tol in raw.items():
        at = f"{where}: 'model_check.tolerance.{name}'"
        if not isinstance(tol, dict) or set(tol) - TOLERANCE_KEYS:
            raise CheckError(f"{at} takes {sorted(TOLERANCE_KEYS)}")
        pct = tol.get("pct")
        if (isinstance(pct, bool) or not isinstance(pct, (int, float))
                or not 0 < pct <= MAX_PCT):
            raise CheckError(f"{at}: 'pct' must be a number above 0 and at "
                             f"most {MAX_PCT:g}, got {pct!r}")
        of = tol.get("of", name)
        if not isinstance(of, str) or of not in raw:
            raise CheckError(f"{at}: 'of' must name a measure that has a "
                             f"tolerance here too, got {of!r}")
        # simlib.parse_measures gives names in lower case
        out[name.lower()] = {"pct": float(pct), "of": of.lower()}
    if len(out) != len(raw):
        raise CheckError(f"{where}: 'model_check.tolerance' names one "
                         "measure twice (ngspice names ignore case)")
    return out


def validate_config(raw, analog_kind: str, where: str) -> dict | None:
    """`model_check` from cosim_bench.json; None when there is none."""
    if raw is None:
        return None
    if analog_kind != "ideal":
        raise CheckError(f"{where}: 'model_check' compares an ideal model "
                         f"with its cell, and this bench is {analog_kind!r}")
    if not isinstance(raw, dict):
        raise CheckError(f"{where}: 'model_check' must be a mapping")
    unknown = sorted(set(raw) - CONFIG_KEYS)
    if unknown:
        raise CheckError(f"{where}: 'model_check' has unknown keys "
                         f"{unknown}; it takes {sorted(CONFIG_KEYS)}")
    for key in ("bench", "cell"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise CheckError(f"{where}: 'model_check' has no non-empty "
                             f"{key!r}")
    model = raw.get("model")
    if model is not None and (not isinstance(model, str)
                              or not model.strip()):
        raise CheckError(f"{where}: 'model_check.model' must name a .subckt")
    if Path(raw["bench"]).name != raw["bench"]:
        raise CheckError(f"{where}: 'model_check.bench' must be a file in "
                         f"tb/, got {raw['bench']!r}")
    return {"bench": raw["bench"], "cell": raw["cell"], "model": model,
            "pins": _names(raw.get("pins", {}), where, "pins"),
            "tolerance": _tolerance(raw.get("tolerance"), where),
            "unchecked_ports": _names(raw.get("unchecked_ports", {}), where,
                                      "unchecked_ports")}


def _statements(text: str) -> list[str]:
    """Joined lines without comments: `*` lines, and what follows `;` or a
    `$` that stands alone (`$&name` is a control-block variable). `w = 1` is
    written `w=1`, so one token holds a parameter."""
    lines = (re.sub(r"\s*=\s*", "=", re.split(r";|\s\$\s", ln)[0].strip())
             for ln in netlistlib.join_continuations(text))
    return [ln for ln in lines if ln and not ln.startswith("*")]


def subckts(text: str) -> dict[str, list[str]]:
    """{name, lower case: pins} of every .subckt the text itself defines."""
    found = netlistlib.subckt_pins("\n".join(_statements(text)))
    return {name: ports_only(pins) for name, pins in found.items()}


def instantiated(text: str) -> set[str]:
    """The subcircuits the text's X lines instantiate, lower case."""
    calls = (ports_only(ln.lower().split()[1:]) for ln in _statements(text)
             if ln[:1] in "xX")
    return {call[-1] for call in calls if call}


def tops(text: str) -> set[str]:
    """The subcircuits the text defines and does not use itself."""
    return set(subckts(text)) - instantiated(text)


# a crossing timed with no edge to start it, or from `trig at=` zero
TIMED = re.compile(r"\.?meas(?:ure)?\s+tran\s+(\S+)\s+(?:(?:find\s+time\s+)?"
                   r"when\s|(?:.*\s)?trig\s+at=\{?(?:0+\.?0*|\.0+)"
                   r"(?:e[+-]?\d+)?[a-z]*\}?(?:\s|$))", re.I)
MEASURED = re.compile(r"\.?meas(?:ure)?\s+tran\s+(\S+)", re.I)
LET = re.compile(r"let\s+(\w+)=(.*)", re.I)
PRINTED = re.compile(r"(\w+)=\$&(\w+)")
# a minus between two values, once the exponents (1e-6) are out
EXPONENT = re.compile(r"(?<![\w.])(\d+\.?\d*|\.\d+)e[+-]?\d+", re.I)
MINUS = re.compile(r"[\w)}]\s*-")


def _calls(text: str) -> dict[str, set[str]]:
    """{subcircuit the text defines: those its own X lines instantiate}."""
    out, name = {}, None
    for ln in _statements(text):
        words = ln.lower().split()
        if words[0] == ".subckt" and len(words) > 1:
            name = words[1]
            out[name] = set()
        elif words[0] == ".ends":
            name = None
        elif name and ln[:1] in "xX":
            out[name].update(ports_only(words[1:])[-1:])
    return out


def cell_tops(texts: list[str], top: str | None) -> set[str]:
    """The subcircuits that are the cell in the netlists `texts`: the spec's
    `top` and every wrapper that reaches it, through any of the files. With
    no such `top`, every one its own file leaves unused."""
    top = (top or "").lower()
    calls: dict[str, set[str]] = {}
    for text in texts:
        for name, used in _calls(text).items():
            calls.setdefault(name, set()).update(used)
    if top not in calls:
        return set().union(*(tops(t) for t in texts))
    found, more = set(), {top}
    while more:
        found |= more
        more = {n for n, used in calls.items() if used & found} - found
    return found


def from_time_zero(bench_text: str, tolerance: dict) -> list[str]:
    """Declared measures that time a crossing from t = 0, whatever name the
    bench prints them under or whatever they are scaled by. That number holds
    the delay before the edge, so a share of it hides a slow model. A `let`
    that subtracts (takes the edge's own time off) is taken at its word."""
    timed, printed = set(), {}
    for ln in _statements(bench_text):
        if m := TIMED.match(ln):
            timed.add(m.group(1).lower())
        elif m := MEASURED.match(ln):
            timed.discard(m.group(1).lower())
        elif m := LET.match(ln):
            name, value = m.group(1).lower(), EXPONENT.sub(r"\1", m.group(2))
            late = (timed & set(re.findall(r"\w+", value.lower()))
                    and not MINUS.search(value))
            (timed.add if late else timed.discard)(name)
        elif ln[:4].lower() == "echo":
            printed.update((name.lower(), source.lower() in timed)
                           for name, source in PRINTED.findall(ln))
    return sorted(n for n in tolerance
                  if printed.get(n.lower(), n.lower() in timed))


def bench_gaps(bench_text: str, sized: bool) -> list[str]:
    """What the bench must use and does not. A bench that leaves the gate's
    supply or sizing out compares some other cell than the one that ships."""
    lines = _statements(bench_text)
    need = ["{{NETLIST}}", "{{VDD}}"] + (["{{SIZING}}"] if sized else [])
    gaps = [n for n in need if not any(n in ln for ln in lines)]
    return gaps + ([] if DUT in instantiated(bench_text) else [DUT])


def model_subckt(model_text: str, name: str | None,
                 where: str) -> tuple[str, list[str]]:
    """(name, ports) of the subcircuit that is the model: the one declared,
    else the only one no other in the file instantiates."""
    pins = subckts(model_text)
    found = (sorted(tops(model_text)) if name is None
             else [n for n in pins if n == name.lower()])
    if len(found) != 1:
        raise CheckError(f"{where}: cannot tell which .subckt is the model, "
                         f"it has {sorted(pins)} - name one in "
                         "'model_check.model'")
    return found[0], pins[found[0]]


def ports_only(tokens: list[str]) -> list[str]:
    """The pins of a .subckt line without its `name=value` parameters."""
    out = []
    for tok in tokens:
        if "=" in tok or tok.lower() == "params:":
            break
        out.append(tok)
    return out


def cell_nodes(cell_pins: list[str], ports: list[str], cfg: dict,
               where: str) -> list[str]:
    """What each cell pin is wired to, in the cell's pin order: a model port,
    GROUND, OPEN or SUPPLY. Refuses a pin with nothing to drive it, one sent
    past the port of its own name, and a port that reaches no pin."""
    lower = {p.lower(): p for p in ports}
    pins = {k.lower(): v for k, v in cfg["pins"].items()}
    stray = sorted(set(pins) - {p.lower() for p in cell_pins})
    if stray:
        raise CheckError(f"{where}: 'model_check.pins' names {stray}, which "
                         f"are not pins of {cfg['cell']} ({cell_pins})")
    nodes = []
    for pin in cell_pins:
        port = pins.get(pin.lower(), pin)
        if pin.lower() in lower and port.lower() != pin.lower():
            raise CheckError(f"{where}: 'model_check.pins' sends cell pin "
                             f"{pin!r} to {port!r}, and the model has a port "
                             f"{pin!r} of its own")
        tied = pin.lower() in pins and port.lower() in (GROUND, OPEN, SUPPLY)
        if port.lower() not in lower and not tied:
            raise CheckError(
                f"{where}: cell pin {pin!r} goes to {port!r}, which is not "
                f"a port of the model ({ports}) - map it in "
                "'model_check.pins' to a port, or to \"0\", \"supply\" or "
                "\"open\"")
        nodes.append(lower.get(port.lower(), port.lower()))
    unwired = [p for p in ports if p not in nodes]
    if unwired:
        raise CheckError(f"{where}: model ports {unwired} reach no pin of "
                         f"{cfg['cell']} - map them in 'model_check.pins'")
    return nodes


def wrapper(source: Path, subckt: str, nodes: list[str], ports: list[str],
            vdd: float, cut: str | None = None) -> str:
    """The netlist one run puts behind the bench: `model_check_dut` with the
    model's ports around `subckt` from `source`. `cut` is a port taken off
    it, both ends left at ground through CUT_OHM."""
    inner, ties = [], []
    for i, node in enumerate(nodes):
        if node in ports:
            inner.append(f"{DUT}_cut" if node == cut else node)
        elif node == GROUND:
            inner.append(GROUND)
        else:
            tie = f"{DUT}_tie_{i}"  # no port of a model has such a name
            inner.append(tie)
            ties.append(f"vtie_{i} {tie} 0 {vdd:g}" if node == SUPPLY
                        else f"rtie_{i} {tie} 0 {CUT_OHM}")
    out = [f"* {DUT}: {subckt}" + (f" with port {cut} cut off" if cut else ""),
           f".include '{Path(source).resolve()}'",
           f".subckt {DUT} {' '.join(ports)}",
           f"xdut {' '.join(inner)} {subckt}", *ties]
    if cut is not None:
        out += [f"rcut_port {cut} 0 {CUT_OHM}",
                f"rcut_dut {DUT}_cut 0 {CUT_OHM}"]
    return "\n".join([*out, f".ends {DUT}", ""])


def missing(measures: dict, tolerance: dict) -> list[str]:
    """Declared measures a run gave no finite number for."""
    return sorted(n for n in tolerance
                  if not isinstance(measures.get(n), (int, float))
                  or not math.isfinite(measures[n]))


def cut_ran(run: dict) -> bool:
    """Whether a run with a port cut off is evidence. It ran to its end and
    printed some number, or it was not killed and ngspice said it could not
    solve the circuit. A run that died gives no numbers either, and that says
    nothing about the port."""
    errors, rc = set(run["engine_errors"]), run["returncode"]
    if "sim_timeout" in errors or not 0 <= rc < 128:
        return False
    if errors & NOT_SOLVED:
        return True
    # a .meas that found no crossing is an ngspice_error of a finished run
    return (rc == 0 and errors <= {"ngspice_error"}
            and any(math.isfinite(v) for v in run["measures"].values()))


def compare(model: dict, cell: dict, tolerance: dict) -> dict:
    """{measure: {model, cell, diff, allowed, ok}} over every declared
    measure. `allowed` is pct of the cell's own value of `of`."""
    out = {}
    for name, tol in tolerance.items():
        diff = model[name] - cell[name]
        allowed = abs(cell[tol["of"]]) * tol["pct"] / 100.0
        out[name] = {"model": model[name], "cell": cell[name], "diff": diff,
                     "allowed": allowed, "pct": tol["pct"], "of": tol["of"],
                     "ok": abs(diff) <= allowed}
    return out


def moved(cut: dict, model: dict, rows: dict) -> list[str]:
    """The declared measures a cut port moved further than the comparison
    allows, or stopped from settling to a number at all."""
    gone = missing(cut, rows)
    return sorted(set(gone) | {n for n, r in rows.items() if n not in gone
                               and abs(cut[n] - model[n]) > r["allowed"]})


def loose(cuts: list[dict], model: dict,
          rows: dict) -> dict[str, float | None]:
    """{measure: the furthest any cut moved it, None when no cut left it a
    value} for each measure that agrees
    with an allowance over LOOSE_PCT of that move. It would agree whatever the
    model does: a constant, or one held to a share of something larger. A cut
    that stops a measure from having a value is a move of any size, but only
    for a measure held to its own value."""
    out = {}
    for name, row in rows.items():
        gone = any(missing(c, {name: None}) for c in cuts)
        if not row["ok"] or (gone and row["of"] == name):
            continue
        reach = max((abs(c[name] - model[name]) for c in cuts
                     if not missing(c, {name: None})), default=None)
        if not reach or row["allowed"] > reach * LOOSE_PCT / 100.0:
            out[name] = reach
    return out
