#!/usr/bin/env python
"""correlate.py - lab measurements against the recorded simulation bands.

    correlate.py --workspace DIR [--run NAME] [--out FILE]
    correlate.py --lab DIR --band FILE [--out FILE]

Reads silicon/<run>/measures.json (every run, or the one named) and holds
each point to what the block recorded at the bench's own supply and
temperature: sim_pvt's corners, widened by mc's tt spread when there is one
(engine/lib/siliconlib.py has the file format and the rules). `refit` entries
give a model parameter from lab data over the simulated one (Kvco_lab /
Kvco_tt), a finding when it is more than 15 % off (or the entry's own
`within`); the calibration file itself is never written.

The second form is for a circuit with no chip-flow workspace: --band is a
file of simulated corners shaped like sim_pvt's `facts.results`.

A finding names the model, the bench or the extraction as the thing to fix,
not the silicon. Not a gate and records nothing. Exit 0 when every point that
counts is in band and every refit in tolerance, 1 on findings, 2 on an error (checklib's contract).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import checklib  # noqa: E402
import siliconlib  # noqa: E402

SCRIPT = "correlate"
WHY = {
    "unpredicted_measure": "no record predicts this name: fix the name, or "
                           "add the measure to a bench",
    "ambiguous_bench": "recorded by more than one bench or condition, which "
                       "are not one band: name the point's `bench` or "
                       "`condition`",
    "conditions_missing": "give vdd and temp_c, or it can't be compared",
    "outside_sweep": "measured outside the supply or temperature range the "
                     "corners swept: simulate that condition first",
    "no_band": "one simulated value and no spread to be inside of: compare "
               "it by hand",
}


def finding(row: dict, file: str) -> dict:
    kind, name = row["status"], row["measure"]
    if kind.startswith("out_of_band"):
        lo, hi = row["band"]
        why = (f"{row['value']:g} is {'below' if kind.endswith('low') else 'above'} "
               f"the simulated {lo:g} to {hi:g} ({row['basis']}): look at the "
               "model, the bench and the extraction")
        kind = "out_of_band"
    else:
        why = WHY[kind]
        if "recorded_by" in row:
            why += f" ({', '.join(row['recorded_by'])})"
    die = f" die {row['die']}" if "die" in row else ""
    return checklib.violation(SCRIPT, "error", file, None, kind, [name],
                              f"{name}{die}: {why}", "siliconlib")


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workspace", help="block workspace with silicon/<run>/")
    ap.add_argument("--run", help="only this run (default: every run)")
    ap.add_argument("--lab", help="a run directory outside any workspace")
    ap.add_argument("--band", help="simulated corners for --lab")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)
    if bool(args.workspace) == bool(args.lab) or bool(args.lab) != bool(args.band):
        raise checklib.CheckError("give --workspace, or --lab with --band")
    if args.workspace:
        ws = Path(args.workspace)
        dirs = [d for d in siliconlib.runs(ws) if args.run in (None, d.name)]
        if not dirs:
            raise checklib.CheckError(
                "no silicon/<run>/measures.json to compare"
                + (f" for run {args.run}" if args.run else ""))
        recs = siliconlib.block_records(ws)
    else:
        ws = Path(args.lab)
        dirs, recs = [ws], siliconlib.band_records(args.band)
    out, violations = [], []
    for d in dirs:
        lab = siliconlib.load_run(d)
        rows, summary = siliconlib.compare(lab, recs)
        file = (d / "measures.json").relative_to(ws).as_posix()
        violations += [finding(r, file) for r in rows
                       if r["status"] not in ("in_band", "not_counted")]
        if not summary["compared"]:
            violations.append(checklib.violation(
                SCRIPT, "error", file, None, "nothing_compared", [],
                "no point in this run was compared with a band", "siliconlib"))
        if lab.get("refit") and not args.workspace:
            raise checklib.CheckError("a refit needs --workspace: its `cal` is "
                                      "a file of the block")
        fits = [siliconlib.refit(e, ws) for e in lab.get("refit") or []]
        violations += [checklib.violation(
            SCRIPT, "error", file, None, "refit_off", [f["name"]],
            f"{f['name']}: the lab value is {f['lab_over_model']:.3g} times the "
            f"model's, more than {100 * f['within']:g} % off: check the units, "
            "then the model, the bench and the extraction", "siliconlib")
            for f in fits if not f["in_tolerance"]]
        out.append({"run": lab.get("run") or d.name, "source": lab["source"],
                    "summary": summary, "rows": rows,
                    "refit": fits})
    return checklib.report(SCRIPT, dirs[0] / "measures.json", violations,
                           records=recs["read"], runs=out), args.out


def main(argv=None) -> int:
    return checklib.cli_wrap(SCRIPT, lambda: run(argv), argv)


if __name__ == "__main__":
    raise SystemExit(main())
