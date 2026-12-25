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
declared measure is one the bench cannot see a difference on.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

import netlistlib
from checklib import CheckError

DUT = "model_check_dut"
CONFIG_KEYS = {"bench", "cell", "pins", "tolerance", "unchecked_ports"}
TOLERANCE_KEYS = {"pct", "of"}
# A model further than this from its cell is not a model of it, whatever the
# bench declares.
MAX_PCT = 10.0
GROUND = "0"
# ohm to ground on both sides of a cut port, so neither node floats
CUT_OHM = "1e12"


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
    if Path(raw["bench"]).name != raw["bench"]:
        raise CheckError(f"{where}: 'model_check.bench' must be a file in "
                         f"tb/, got {raw['bench']!r}")
    return {"bench": raw["bench"], "cell": raw["cell"],
            "pins": _names(raw.get("pins", {}), where, "pins"),
            "tolerance": _tolerance(raw.get("tolerance"), where),
            "unchecked_ports": _names(raw.get("unchecked_ports", {}), where,
                                      "unchecked_ports")}


def dut_wired(bench_text: str) -> bool:
    """Whether the bench includes {{NETLIST}} and instantiates the DUT."""
    lines = [ln.strip() for ln in netlistlib.join_continuations(bench_text)]
    lines = [ln for ln in lines if ln and not ln.startswith("*")]
    return (any("{{NETLIST}}" in ln for ln in lines)
            and any(re.match(rf"x\S*\s.*\s{DUT}\s*$", ln, re.I)
                    for ln in lines))


def model_subckt(model_text: str, where: str) -> tuple[str, list[str]]:
    """(name, ports) of the one subcircuit the model file is read as: the
    only one, or the one no other in the file instantiates."""
    pins = netlistlib.subckt_pins(model_text)
    used = {tok.lower() for ln in netlistlib.join_continuations(model_text)
            if ln.strip()[:1] in ("x", "X") for tok in ln.split()[1:]}
    tops = [n for n in pins if n not in used]
    if len(tops) != 1:
        raise CheckError(f"{where} must hold one top .subckt to compare "
                         f"with the cell, found {sorted(tops)}")
    return tops[0], ports_only(pins[tops[0]])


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
    """The model port each cell pin is wired to, in the cell's pin order.
    Refuses a pin with nothing to drive it and a port that reaches none."""
    lower = {p.lower(): p for p in ports}
    pins = {k.lower(): v for k, v in cfg["pins"].items()}
    stray = sorted(set(pins) - {p.lower() for p in cell_pins})
    if stray:
        raise CheckError(f"{where}: 'model_check.pins' names {stray}, which "
                         f"are not pins of {cfg['cell']} ({cell_pins})")
    nodes = []
    for pin in cell_pins:
        port = pins.get(pin.lower(), pin)
        if port != GROUND and port.lower() not in lower:
            raise CheckError(
                f"{where}: cell pin {pin!r} goes to {port!r}, which is not "
                f"a port of the model ({ports}) - map it in "
                "'model_check.pins' as cell pin: model port")
        nodes.append(lower.get(port.lower(), GROUND))
    unwired = [p for p in ports if p not in nodes]
    if unwired:
        raise CheckError(f"{where}: model ports {unwired} reach no pin of "
                         f"{cfg['cell']} - map them in 'model_check.pins'")
    return nodes


def wrapper(source: Path, subckt: str, nodes: list[str], ports: list[str],
            cut: str | None = None) -> str:
    """The netlist one run puts behind the bench: `model_check_dut` with the
    model's ports around `subckt` from `source`. `cut` is a port taken off
    it, both ends left at ground through CUT_OHM."""
    inner = [f"cut_{ports.index(n)}" if n == cut else n for n in nodes]
    out = [f"* {DUT}: {subckt}" + (f" with port {cut} cut off" if cut else ""),
           f".include '{Path(source).resolve()}'",
           f".subckt {DUT} {' '.join(ports)}",
           f"xdut {' '.join(inner)} {subckt}"]
    if cut is not None:
        out += [f"rcut_port {cut} 0 {CUT_OHM}",
                f"rcut_dut cut_{ports.index(cut)} 0 {CUT_OHM}"]
    return "\n".join([*out, f".ends {DUT}", ""])


def missing(measures: dict, tolerance: dict) -> list[str]:
    """Declared measures a run gave no finite number for."""
    return sorted(n for n in tolerance
                  if not isinstance(measures.get(n), (int, float))
                  or not math.isfinite(measures[n]))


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
