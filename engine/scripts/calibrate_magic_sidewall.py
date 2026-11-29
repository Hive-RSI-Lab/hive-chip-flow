#!/usr/bin/env python
"""calibrate_magic_sidewall.py - fit magic's sidewall coupling to the field
solve (issue #395).

    calibrate_magic_sidewall.py [--rounds N] [--work DIR] [--write]
                                [--out FILE]

magic applies about half of its tech file's `defaultsidewall c off` rule,
so with the PDK's figures it reads two min-width wires' coupling well
under both a field solve and OpenRCX (#77's 2x gap). This script finds
the c and offset per metal layer that bring magic onto the solve:

  1. fieldsolve2d solves a min-width pair on each layer at 1, 1.5, 2, 3,
     4, 6 and 8x min spacing; the coupling is fitted to A/(s+B), and the
     single wire and the 1, 2, 4, 8x pairs are kept as the reference.
  2. magic extracts the same pairs (pexlib.extract on a generated DEF,
     with calibrated_tech() at the current figures); its coupling is
     fitted the same way to Am/(s+Bm).
  3. magic's scale on c (kappa = Am/c) and shift on the offset
     (Bm - offset) are taken as fixed, and c, offset move to the values
     that land magic's fit on the solver's: c = A/kappa, offset = B -
     (Bm - offset). Two rounds settle it to well under 1 %.

A last extraction at the final figures gives the residuals reported
(magic over the solve, total C and coupling, every reference case).
With --write the figures and the reference go to
engine/reference/magic_sidewall_cal.yaml, which the PEX cross-check
reads. Without it nothing is written and the JSON says what would be.

JSON out; exit 0 when every residual is inside 15 %, 1 when one is not
(the file is not written), 2 when a tool or input is missing.
"""
from __future__ import annotations

import argparse
import re
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "lib"))

import check_timing  # noqa: E402
import checklib  # noqa: E402
import fieldsolve2d  # noqa: E402
import numpy as np  # noqa: E402
import pexlib  # noqa: E402

SCRIPT = "calibrate_magic_sidewall"
PDK = "gf180mcuD"
LENGTH_UM = 100.0
FIT_X = (1, 1.5, 2, 3, 4, 6, 8)            # spacings fitted, x min spacing
REF_X = {"iso": None, "s1": 1, "s2": 2, "s4": 4, "s8": 8}
RESIDUAL_MAX = 0.15

HEADER = """\
# magic sidewall-coupling calibration for {pdk} (issue #395).
# Written by engine/scripts/calibrate_magic_sidewall.py --write; re-run it
# rather than editing the figures by hand.
#
# magic applies about half of its tech file's `defaultsidewall c off`
# coefficient (kappa below: magic's coupling is about kappa*c/(s+off)
# aF/um where the rule reads c/(s+off)), so with the PDK's figures it
# reads the coupling between two minimum-width wires well under a field
# solve and 2x below OpenRCX - the gap #77 measured. pexlib.calibrated_tech()
# writes a copy of the PDK's magic tech with each layer's first (nominal)
# `defaultsidewall allmN metalN` line set to the c and offset below, and
# the cross-check extracts with that copy.
#
# The reference is engine/lib/fieldsolve2d.py's solve of min-width pairs
# at 1, 1.5, 2, 3, 4, 6 and 8x min spacing, fitted to A/(s+B); magic's
# coupling on the same pairs is fitted the same way and c, offset moved
# until magic's fit is the solver's ({rounds} rounds). At these figures
# magic's total C lands at {ct_lo:.2f}-{ct_hi:.2f}x of the solve on every
# case in `reference` and its coupling at {cc_lo:.2f}-{cc_hi:.2f}x.
# OpenRCX's nom rules read the same cases high (1.01-1.25x when this was
# fitted; tests/test_pexlib.py's slow fixture test holds both).
#
# Units: c aF/um (per um of facing length), offset um, reference aF/um.
# Metal5's reference leaves out the passivation above it (see
# fieldsolve2d), so it is the least exact layer.
"""


def wires_def(layer: str, wires: list[tuple[str, float, float]],
              length_um: float = LENGTH_UM) -> str:
    """A routed DEF of parallel `layer` nets, each (name, x centre um,
    width um) running length_um up the die from a pin named as the net
    (magic names a node by its label, as LibreLane names an I/O net)."""
    dbu = 2000
    y0 = 20 * dbu
    y1 = y0 + int(length_um * dbu)
    pins, nets = [], []
    for name, x_um, w_um in wires:
        h, x = int(w_um * dbu) // 2, int(x_um * dbu)
        pins.append(f"- {name} + NET {name} + DIRECTION INPUT + USE SIGNAL "
                    f"+ PORT + LAYER {layer} ( -{h} -{h} ) ( {h} {h} ) "
                    f"+ PLACED ( {x} {y0} ) N ;")
        nets.append(f"- {name} ( PIN {name} ) + USE SIGNAL + ROUTED "
                    f"{layer} ( {x} {y0} ) ( * {y1} ) ;")
    return (
        'VERSION 5.8 ;\nDIVIDERCHAR "/" ;\nBUSBITCHARS "[]" ;\n'
        f"DESIGN wire ;\nUNITS DISTANCE MICRONS {dbu} ;\n"
        f"DIEAREA ( 0 0 ) ( {60 * dbu} {y1 + 20 * dbu} ) ;\n"
        f"PINS {len(pins)} ;\n" + "\n".join(pins) + "\nEND PINS\n"
        f"NETS {len(nets)} ;\n" + "\n".join(nets)
        + "\nEND NETS\nEND DESIGN\n")


def pair(layer: str, spacing_x: float | None):
    """The wires of one case: a min-width wire `a`, and `b` beside it at
    spacing_x times min spacing (none for the lone wire)."""
    m = fieldsolve2d.STACK[layer]
    ws = [("a", 10.0, m["w"])]
    if spacing_x is not None:
        ws.append(("b", 10.0 + m["w"] + m["s"] * spacing_x, m["w"]))
    return ws


def fit_coupling(s_um, cc):
    """(A, B) of cc = A/(s+B): s is linear in 1/cc."""
    slope, icpt = np.polyfit(1 / np.asarray(cc), np.asarray(s_um), 1)
    return float(slope), float(-icpt)


def pdk_rules(tech_text: str) -> dict[str, tuple[float, float]]:
    """{layer: (c, off)}: the first defaultsidewall line per metal."""
    out = {}
    for i in range(1, 6):
        m = re.search(rf"^\s*defaultsidewall\s+allm{i}\s+metal{i}\s+(\S+)"
                      r"\s+(\S+)", tech_text, re.M)
        if not m:
            raise pexlib.PexError(f"the PDK's magic tech has no "
                                  f"`defaultsidewall allm{i} metal{i}` line")
        out[f"Metal{i}"] = (float(m.group(1)), float(m.group(2)))
    return out


def magic_case(ctx, layer, spacing_x, cal, work: Path):
    """(total C of a, coupling a-b) in aF/um from magic at `cal`."""
    tag = "iso" if spacing_x is None else f"s{spacing_x:g}"
    d = work / f"{layer}_{tag}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "w.def").write_text(wires_def(layer, pair(layer, spacing_x)),
                             encoding="utf-8")
    caps, _ = pexlib.extract(check_timing.EDA_BIN, checklib.run_tool,
                             ctx["tlef"], [], d / "w.def", "wire",
                             d / "magic", 300, magic_tech=ctx["mtech"],
                             cal=cal)
    cc = 0.0
    for line in (d / "magic" / "flat.spice").read_text(
            encoding="utf-8").splitlines():
        t = line.split()
        if len(t) >= 4 and t[0][:1] in "Cc" and {t[1], t[2]} == {"a", "b"}:
            cc += pexlib._si(t[3])
    per_um = 1000 / LENGTH_UM                  # fF over the wire -> aF/um
    return caps["a"] * per_um, cc * per_um


def run(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--work", help="scratch directory (default: a temp one)")
    ap.add_argument("--write", action="store_true",
                    help=f"write {pexlib.SIDEWALL_CAL.name}")
    ap.add_argument("--out", help="write the JSON report here")
    a = ap.parse_args(argv)
    pdk_root = check_timing._pdk_root()
    pdk = pdk_root / PDK
    ctx = {"tlef": pdk / "libs.ref" / "gf180mcu_fd_sc_mcu7t5v0" / "techlef"
           / "gf180mcu_fd_sc_mcu7t5v0__nom.tlef",
           "mtech": pdk / "libs.tech" / "magic" / f"{PDK}.tech"}
    for what, p in ctx.items():
        if not p.is_file():
            raise pexlib.PexError(f"no {what} at {p}: install {PDK} "
                                  "(eda python engine/scripts/check_env.py)")
    pdk_c = pdk_rules(ctx["mtech"].read_text(encoding="utf-8"))
    work = Path(a.work) if a.work else Path(tempfile.mkdtemp(prefix=SCRIPT))

    ref, fits = {}, {}
    for layer, st in fieldsolve2d.STACK.items():
        s_um = [st["s"] * x for x in FIT_X]
        cc = [fieldsolve2d.layer_case(layer, x)["cc"] for x in FIT_X]
        fits[layer] = fit_coupling(s_um, cc)
        ref[layer] = {k: {kk: round(vv, 2) for kk, vv in
                          fieldsolve2d.layer_case(layer, x).items()
                          if kk in ("ctot", "cc")}
                      for k, x in REF_X.items()}

    cal = {layer: {"c": 2 * A, "offset": B, "pdk_c": pdk_c[layer][0],
                   "pdk_offset": pdk_c[layer][1]}
           for layer, (A, B) in fits.items()}
    kappa = {}
    for rnd in range(a.rounds):
        for layer, st in fieldsolve2d.STACK.items():
            s_um = [st["s"] * x for x in FIT_X]
            cc = [magic_case(ctx, layer, x, cal, work / f"r{rnd}")[1]
                  for x in FIT_X]
            Am, Bm = fit_coupling(s_um, cc)
            A, B = fits[layer]
            v = cal[layer]
            kappa[layer] = Am / v["c"]
            shift = Bm - v["offset"]
            v["c"], v["offset"] = A / kappa[layer], B - shift
    for v in cal.values():
        v["c"], v["offset"] = round(v["c"], 3), round(v["offset"], 3)

    residuals, worst = {}, 0.0
    for layer in fieldsolve2d.STACK:
        residuals[layer] = {}
        for k, x in REF_X.items():
            ct, cc = magic_case(ctx, layer, x, cal, work / "final")
            r = {"ctot": round(ct / ref[layer][k]["ctot"], 3)}
            if x is not None:
                r["cc"] = round(cc / ref[layer][k]["cc"], 3)
            residuals[layer][k] = r
            worst = max([worst] + [abs(q - 1) for q in r.values()])
    ok = worst <= RESIDUAL_MAX
    written = None
    if a.write and ok:
        written = write_cal(cal, ref, residuals, a.rounds)
    payload = {"script": SCRIPT, "status": "pass" if ok else "violations",
               "pdk": PDK, "rounds": a.rounds,
               "kappa": {k: round(v, 3) for k, v in kappa.items()},
               "sidewall": cal, "residuals": residuals,
               "worst_residual": round(worst, 3), "written": written,
               "work_dir": str(work)}
    if not ok:
        payload["remediation"] = (
            f"magic stays more than {RESIDUAL_MAX:.0%} off the field solve "
            "after calibration; run more --rounds, or look at the worst "
            "layer's residuals (a non-1/(s+B) coupling, or a PDK rule set "
            "that changed)")
    return payload, a.out


def write_cal(cal, ref, residuals, rounds) -> str:
    """Write the calibration yaml (figures, reference, header stats)."""
    ct = [r["ctot"] for lay in residuals.values() for r in lay.values()]
    cc = [r["cc"] for lay in residuals.values() for r in lay.values()
          if "cc" in r]
    lines = [HEADER.format(pdk=PDK, rounds=rounds, ct_lo=min(ct),
                           ct_hi=max(ct), cc_lo=min(cc), cc_hi=max(cc)),
             f"pdk: {PDK}", "sidewall:"]
    for layer, v in cal.items():
        lines.append(f"  {layer}: {{c: {v['c']:g}, offset: {v['offset']:g},"
                     f" pdk_c: {v['pdk_c']:g}, pdk_offset: "
                     f"{v['pdk_offset']:g}}}")
    lines += ["", "# the solver's figures for one min-width wire alone (iso) "
              "and beside a", "# second at 1, 2, 4 and 8x min spacing: total "
              "C and coupling, aF/um", "reference:"]
    for layer, cases in ref.items():
        lines.append(f"  {layer}:")
        for k, v in cases.items():
            lines.append(f"    {k}: {{ctot: {v['ctot']:g}, cc: {v['cc']:g}}}")
    pexlib.SIDEWALL_CAL.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(pexlib.SIDEWALL_CAL.relative_to(SCRIPTS.parents[1]))


def main(argv=None) -> int:
    return checklib.cli_wrap(SCRIPT, lambda: run(argv))


if __name__ == "__main__":
    raise SystemExit(main())
