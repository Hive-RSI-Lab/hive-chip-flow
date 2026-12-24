#!/usr/bin/env python
"""characterize.py - one cell's liberty, one .lib per corner (engine/lib/charlib.py).

    characterize.py --cell C --out DIR [--extracted X] [--schematic S]
        [--library L] [--template-corner tt_025C_3v30] [--template-lib F]
        [--cell-lib F --reference-cell R] [--nominal-vdd 3.3]
        [--corners-yaml F] [--names N ...] [--slew-index I ...]
        [--load-index I ...] [--constraint-index I ...] [--checks N] [--seed N]

The netlist is --extracted when that file exists, else --schematic, else the
library's own spice. With no --names, the default corners of corners.yaml. The
index options pick a subset of the template's own points. --cell-lib holds the
cell group of a cell the template lib does not have; --reference-cell is the
PDK cell its index points come from.

A corner at the shipped lib's tt_025C_3v30 (within 2 C) is also compared with the
shipped cell, when the library has it: a `shipped_drift` warning per arc or pin
and quantity outside charlib's shipped bands, each point in `items`. It never
changes the status; the report's `shipped` says what was compared and what was
not, and why.

Exit 0: every corner's tables passed the self-check. 1: a table is off, written
as *.rejected.lib, each point in `violations`. 2: refused, with a remediation.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "lib"))
sys.path.insert(0, str(HERE))

import charlib  # noqa: E402
import checklib  # noqa: E402
import corners as corners_mod  # noqa: E402
import layoutlib  # noqa: E402

DEFAULT_LIBRARY = "gf180mcu_fd_sc_mcu7t5v0"
DEFAULT_TEMPLATE = "tt_025C_3v30"


def compare_with_shipped(report: dict, corners: list[dict], library: str,
                         ref: Path) -> tuple[dict, list[dict]]:
    """({corner: what was compared and skipped}, shipped_drift warnings)."""
    want = charlib.SHIPPED_REFERENCE
    path = ref / "lib" / f"{want['library']}__{want['corner']}.lib"
    facts, warnings, shipped, unread = {}, [], None, None
    for corner in corners:
        name = corner["name"]
        done = report["corners"][name]
        why = None
        if library != want["library"]:
            why = f"the bands were measured on {want['library']}, not {library}"
        elif (corner["process"] != want["process"]
              or abs(corner["temp_c"] - want["temp_c"]) > want["temp_within_c"]
              or abs(done["vdd"] - want["vdd"]) > 1e-6):
            why = f"the corner is not {want['corner']}"
        elif not path.is_file():
            why = f"no shipped lib at {path.name}"
        elif shipped is None:
            try:
                _, shipped = charlib.split_library(
                    path.read_text(encoding="utf-8", errors="replace"),
                    report["cell"])
            except charlib.Refused as exc:
                shipped, unread = "", (
                    f"{report['cell']} is not in {path.name}"
                    if exc.kind == "cell_not_in_template"
                    else f"{path.name}: {exc}")
        if why is None and not shipped:
            why = unread
        if why:
            facts[name] = {"compared": 0, "skipped": [why]}
            continue
        cell = charlib.parse_liberty(
            Path(done["lib"]).read_text(encoding="utf-8")).sub("cell")[0]
        result = charlib.shipped_drift(cell, shipped, report["netlist_kind"])
        facts[name] = {"compared": result["compared"],
                       "skipped": result["skipped"]}
        warnings += [_drift_warning(report, name, d) for d in result["drift"]]
    return facts, warnings


def _drift_warning(report: dict, corner: str, drift: dict) -> dict:
    lines = [_drift_point(p) for p in drift["points"]]
    msg = (f"{corner}: {report['cell']} {drift['where']} {drift['quantity']} is "
           f"outside the shipped band at {len(lines)} point"
           f"{'s' if len(lines) > 1 else ''}: {lines[0]}")
    v = checklib.violation("characterize", "warning", report["netlist"],
                           report["cell"], "shipped_drift",
                           [corner, drift["where"]], msg, "charlib")
    v["items"] = [{"msg": line, **p}
                  for line, p in zip(lines, drift["points"])]
    return v


def _drift_point(p: dict) -> str:
    at = [f"when {p['when']}"] if p.get("when") else []
    at += [f"{label} {p[key]:g} {unit}" + (f" [{p[index]}]" if index in p else "")
           for key, label, unit, index in (
               ("slew", "slew", "ns", "i"), ("load", "load", "pF", "j"),
               ("data_slew", "data slew", "ns", "i"),
               ("clock_slew", "clock slew", "ns", "j")) if key in p]
    where = f" at {', '.join(at)}" if at else ""
    return f"{p['table']}{where}: {p['value']:.5g}, shipped {p['shipped']:.5g}"


def run(args) -> dict:
    pdk = layoutlib.pdk_root()
    ref = pdk / "libs.ref" / args.library
    template = (Path(args.template_lib) if args.template_lib else
                ref / "lib" / f"{args.library}__{args.template_corner}.lib")
    if not template.is_file():
        raise charlib.Refused("bad_template", f"no template lib at {template}")
    schematic = Path(args.schematic) if args.schematic else (
        ref / "spice" / f"{args.library}.spice")
    data = corners_mod.load(args.corners_yaml or corners_mod.DEFAULT_YAML)
    corners = (corners_mod.corners_by_name(data, args.names) if args.names
               else corners_mod.default_corners(data))
    report = charlib.characterize(
        args.cell, template_lib=template, corners=corners,
        nominal_vdd=args.nominal_vdd, out_dir=Path(args.out), pdk=pdk,
        schematic=schematic, extracted=args.extracted,
        cell_text=(Path(args.cell_lib).read_text(encoding="utf-8")
                   if args.cell_lib else None),
        reference_cell=args.reference_cell, slew_indices=args.slew_index,
        load_indices=args.load_index, constraint_indices=args.constraint_index,
        checks=args.checks, seed=args.seed)
    violations = [
        checklib.violation("characterize", "error", report["netlist"],
                           args.cell, f"table_off_{p['table']}", [name],
                           f"{name}: {p}", "charlib")
        for name, c in report["corners"].items()
        for p in c["check"]["failed"]]
    shipped, warnings = compare_with_shipped(report, corners, args.library, ref)
    violations += warnings
    return {"script": "characterize", "status":
            "pass" if report["ok"] else "violations",
            "counts": checklib.summarize(violations), "violations": violations,
            "shipped": shipped, **report}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cell", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--extracted")
    ap.add_argument("--schematic")
    ap.add_argument("--library", default=DEFAULT_LIBRARY)
    ap.add_argument("--template-corner", default=DEFAULT_TEMPLATE)
    ap.add_argument("--template-lib")
    ap.add_argument("--cell-lib")
    ap.add_argument("--reference-cell")
    ap.add_argument("--nominal-vdd", type=float, default=3.3)
    ap.add_argument("--corners-yaml")
    ap.add_argument("--names", nargs="+")
    ap.add_argument("--slew-index", type=int, nargs="+")
    ap.add_argument("--load-index", type=int, nargs="+")
    ap.add_argument("--constraint-index", type=int, nargs="+")
    ap.add_argument("--checks", type=int, default=charlib.DEFAULT_CHECKS)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--json")
    args = ap.parse_args(argv)
    try:
        return checklib.emit(run(args), args.json)
    except (charlib.Refused, checklib.CheckError, layoutlib.LayoutError) as exc:
        return checklib.emit({"script": "characterize", "status": "error",
                              "kind": getattr(exc, "kind", "error"),
                              "error": str(exc), "remediation": str(exc)},
                             args.json)


if __name__ == "__main__":
    sys.exit(main())
