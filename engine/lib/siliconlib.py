"""siliconlib.py - lab numbers read against the recorded simulation bands.

A lab run is one directory, `silicon/<run>/`, holding `measures.json`:

    {"run": "2027-05-ttgf26c",
     "source": "who measured it, with what, and where the raw data is",
     "points": [
       {"measure": "vco_kvco_mhz_per_v", "value": 95.1, "die": "3",
        "vdd": 3.3, "temp_c": 25,
        "bench": "pll_analog_vco_tb.cir",    # optional, see below
        "condition": "no_pad",               # optional, see below
        "conditions": {"N": 4},              # optional, listed, NOT compared
        "count": false, "why": "..."}],      # optional, see below
     "refit": [                              # optional
       {"name": "kvco", "cal": "tb/pll_analog_cal.json",
        "table": "vco.f_hz_vs_vctrl", "at_y": 1e8, "window_x": 0.25,
        "within": 0.15,                      # optional, the default
        "points": [[1.4, 7.4e7], ...]},
       {"name": "icp_up", "cal": "tb/pll_analog_cal.json",
        "key": "icp_up_mid_a", "value": 2.0e-5}]}

`measure` is a name the block's own records use, in the same unit.

Which band. The recorded sweep mixes process with temperature and supply, so
min to max over all of it is wide: the PLL's Kvco spans 50 to 142 MHz/V over
its 31 corners, and a chip 1.3 times too steep at room temperature sits
inside that. A bench knows its supply and temperature, so a point is held to
the corners recorded AT its conditions (`basis: matched`: supply within 2 %,
temperature within 10 C, at least two transistor process settings, so what is
left is process; typical transistors with fast and slow resistors alone are
not a process band). Only when the sweep has no such corners does the point fall
back to every corner (`basis: all_corners`), which the row and the summary
say, since an in_band there is weak evidence. A point outside the swept
supply or temperature is `outside_sweep`, never compared.

Two benches can record one name, and one bench can record it under several
named conditions (r2r_dac's no_pad). Those are different circuits, so they are
never pooled: a point whose name has more than one must say which `bench` or
`condition` it is, or it reads `ambiguous_bench`. `conditions` is free text
for the reader: no record carries it, so nothing here checks it, and a row
that has some says `conditions_checked: false`.

mc widens a matched band with its tt mean +- K_SIGMA sigma: mismatch moves a
die too, and the corners hold none.

Statuses: in_band, out_of_band_low, out_of_band_high, unpredicted_measure (no
record has the name), ambiguous_bench, conditions_missing, outside_sweep, no_band (one
recorded value, nothing to be inside of), not_counted (`count: false` with a
`why`: listed, never scored). Only the first three are comparisons, and
everything but in_band and not_counted is a finding. The finding is against
the model, the bench or the extraction: the silicon is what it is.

A refit further than `within` from the model's own value is a finding too.
"""
from __future__ import annotations

import math
from pathlib import Path

import checklib

K_SIGMA = 3.0
VDD_TOL = 0.02          # relative
TEMP_TOL_C = 10.0
REFIT_TOL = 0.15        # relative, a refit entry's `within` replaces it
REL_EPS = 1e-9          # a recorded value read back is inside its own band
COMPARED = ("in_band", "out_of_band_low", "out_of_band_high")


def is_num(v) -> bool:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:       # an integer too long for a float
        return False


def _load(path, what: str) -> dict:
    """load_json, with a file that is not UTF-8 text or not an object refused
    the same way as one that is not JSON."""
    try:
        data = checklib.load_json(path, what)
    except ValueError as exc:   # bad UTF-8, or an integer past int()'s limit
        raise checklib.CheckError(
            f"{what} {Path(path).name} is not readable JSON text: {exc}") from exc
    if not isinstance(data, dict):
        raise checklib.CheckError(f"{what} {Path(path).name} is not an object")
    return data


def load_run(path) -> dict:
    """A lab run's measures.json, refused when a point cannot be read."""
    p = Path(path)
    if p.is_dir():
        p = p / "measures.json"
    data = _load(p, "lab measures")
    pts = data.get("points")
    if not isinstance(pts, list) or not pts:
        raise checklib.CheckError(
            f"{p.name} holds no points: write a non-empty `points` list")
    if not str(data.get("source") or "").strip():
        raise checklib.CheckError(
            f"{p.name} has no `source`: say who measured it and with what")
    for i, pt in enumerate(pts):
        where = f"{p.name} points[{i}]"
        if not isinstance(pt, dict) or not isinstance(pt.get("measure"), str):
            raise checklib.CheckError(f"{where} names no measure")
        if not is_num(pt.get("value")):
            raise checklib.CheckError(
                f"{where} ({pt['measure']}) value is not a finite number: "
                f"{pt.get('value')!r}")
        for k in ("vdd", "temp_c"):
            if pt.get(k) is not None and not is_num(pt[k]):
                raise checklib.CheckError(
                    f"{where} ({pt['measure']}) {k} is not a number: {pt[k]!r}")
        for k in ("bench", "condition"):
            if pt.get(k) is not None and not isinstance(pt[k], str):
                raise checklib.CheckError(
                    f"{where} ({pt['measure']}) {k} is not a name: {pt[k]!r}")
        if not isinstance(pt.get("count", True), bool):
            raise checklib.CheckError(f"{where} count must be true or false")
        if pt.get("count", True) is False and not str(pt.get("why") or "").strip():
            raise checklib.CheckError(
                f"{where} ({pt['measure']}) is not counted but says no `why`")
    fits = data.get("refit") or []
    if not isinstance(fits, list) or not all(isinstance(e, dict) for e in fits):
        raise checklib.CheckError(f"{p.name} `refit` must be a list of objects")
    return data


def _objects(raw, what) -> list[dict]:
    if not isinstance(raw or [], list) or \
            not all(isinstance(r, dict) for r in raw or []):
        raise checklib.CheckError(f"{what} is not a list of objects")
    return raw or []


def _named(raw, what) -> dict:
    if not isinstance(raw or {}, dict):
        raise checklib.CheckError(f"{what} is not an object")
    return raw or {}


def predictions(results, what="results") -> dict[str, list[dict]]:
    """measure -> its recorded values, each with its corner's conditions."""
    out: dict[str, list[dict]] = {}
    for r in _objects(results, what):
        for name, v in _named(r.get("measures"), f"{what} measures").items():
            if not is_num(v):
                continue
            try:
                vdd, temp = float(r["vdd"]), float(r["temp_c"])
            except (KeyError, TypeError, ValueError):
                vdd = temp = None
            out.setdefault(name, []).append({
                "corner": r.get("corner"), "value": float(v), "vdd": vdd,
                "temp_c": temp,
                "setting": (r.get("process"), r.get("passive")),
                "bench": r.get("bench"), "condition": r.get("condition")})
    return out


def block_records(ws: Path) -> dict:
    """What a block recorded: sim_pvt's per-corner values and mc's tt spread
    (its own or its analog side's), and cosim's single values."""
    ws = Path(ws)
    pred: dict[str, list[dict]] = {}
    mc: dict[str, list[dict]] = {}
    single: dict[str, float] = {}
    read = []
    for base in (ws, ws / "analog"):
        rec = base / "reports" / "recorded"
        for gate in ("sim_pvt", "mc", "cosim"):
            p = rec / f"gate-{gate}.json"
            if not p.is_file():
                continue
            facts = _named(_load(p, f"recorded {gate}").get("facts"),
                           f"recorded {gate} facts")
            read.append(p.relative_to(ws).as_posix())
            if gate == "sim_pvt":
                for k, v in predictions(
                        facts.get("results"), "recorded sim_pvt results").items():
                    pred.setdefault(k, []).extend(v)
            elif gate == "mc":
                for g in _objects(facts.get("groups"), "recorded mc groups"):
                    if g.get("role") != "tt":
                        continue
                    for k, s in (g.get("stats") or {}).items():
                        if is_num(s.get("mean")) and is_num(s.get("sigma")):
                            mc.setdefault(k, []).append({
                                "mean": s["mean"], "sigma": s["sigma"],
                                "bench": g.get("bench"),
                                "condition": g.get("condition")})
            else:
                for k, v in (facts.get("measures") or {}).items():
                    if is_num(v):
                        single[k] = float(v)
    if not read:
        raise checklib.CheckError(
            "no recorded sim_pvt, mc or cosim to compare with: run and record "
            "the block's gates first, or pass --band")
    return {"pred": pred, "mc": mc, "single": single, "read": read}


def band_records(path) -> dict:
    """The same from a band file: {"results": [...]} shaped as sim_pvt's
    facts.results, for a circuit that has no chip-flow workspace."""
    pred = predictions(_load(path, "band file").get("results"),
                       "band file results")
    if not pred:
        raise checklib.CheckError(f"{Path(path).name} holds no `results` with "
                                  "numeric measures")
    return {"pred": pred, "mc": {}, "single": {}, "read": [Path(path).name]}


def _near(rows, vdd, temp):
    return [r for r in rows if r["vdd"] is not None
            and abs(r["vdd"] - vdd) <= VDD_TOL * abs(vdd) + 1e-12
            and abs(r["temp_c"] - temp) <= TEMP_TOL_C + 1e-12]


def _swept(rows, vdd, temp) -> bool:
    vs = [r["vdd"] for r in rows if r["vdd"] is not None]
    ts = [r["temp_c"] for r in rows if r["temp_c"] is not None]
    return bool(vs) and \
        min(vs) - VDD_TOL * abs(vdd) <= vdd <= max(vs) + VDD_TOL * abs(vdd) \
        and min(ts) - TEMP_TOL_C <= temp <= max(ts) + TEMP_TOL_C


def _asked(pt: dict, rows: list[dict]) -> list[dict]:
    """The rows of the bench and condition a point names, if it names any."""
    return [r for r in rows if all(pt.get(k) in (None, r[k])
                                   for k in ("bench", "condition"))]


def compare_point(pt: dict, recs: dict) -> dict:
    name, value = pt["measure"], float(pt["value"])
    row = {k: pt[k] for k in ("measure", "value", "die", "vdd", "temp_c",
                              "bench", "condition", "conditions", "why") if pt.get(k) is not None}
    if "conditions" in row:
        row["conditions_checked"] = False
    rows = _asked(pt, recs["pred"].get(name) or [])
    if pt.get("count", True) is False:
        row["status"] = "not_counted"
    elif not rows and name in recs["single"]:
        row.update(status="no_band", predicted=recs["single"][name])
        return row
    elif not rows:
        row["status"] = "unpredicted_measure"
        return row
    if pt.get("vdd") is None or pt.get("temp_c") is None:
        row.setdefault("status", "conditions_missing")
        return row
    if not rows:
        return row
    sources = {(r["bench"], r["condition"]) for r in rows}
    if len(sources) > 1:
        row.setdefault("status", "ambiguous_bench")
        row["recorded_by"] = sorted(" ".join(x for x in s if x) for s in sources)
        return row
    vdd, temp = float(pt["vdd"]), float(pt["temp_c"])
    if not _swept(rows, vdd, temp):
        row.setdefault("status", "outside_sweep")
        return row
    near = _near(rows, vdd, temp)
    matched = len({r["setting"][0] for r in near} - {None}) >= 2
    use = near if matched else rows
    lo, hi = min(r["value"] for r in use), max(r["value"] for r in use)
    if len(use) < 2:
        row.setdefault("status", "no_band")
        row["predicted"] = use[0]["value"]
        return row
    row["basis"] = "matched" if matched else "all_corners"
    spread = [s for s in recs["mc"].get(name) or []
              if (s["bench"], s["condition"]) in sources]
    for s in spread if matched else []:
        lo = min(lo, s["mean"] - K_SIGMA * s["sigma"])
        hi = max(hi, s["mean"] + K_SIGMA * s["sigma"])
        row["mc"] = True
    row.update(band=[lo, hi], corners=sorted({str(r["corner"]) for r in use}))
    typ = [r["value"] for r in near
           if r["setting"][0] in ("typical", "tt")
           and r["setting"][1] in (None, "typical", "tt")]
    if len(set(typ)) == 1:
        row["typical"] = typ[0]
        if typ[0]:
            row["vs_typical"] = value / typ[0]
    eps = REL_EPS * max(abs(lo), abs(hi))
    where = "out_of_band_low" if value < lo - eps else \
        "out_of_band_high" if value > hi + eps else "in_band"
    if row.get("status") == "not_counted":
        row["would_read"] = where
    else:
        row["status"] = where
    return row


def compare(run: dict, recs: dict) -> tuple[list[dict], dict]:
    """One row per point, and the counts over them."""
    rows = [compare_point(p, recs) for p in run["points"]]
    scored = [r for r in rows if r["status"] in COMPARED]
    by: dict[str, int] = {}
    for r in rows:
        by[r["status"]] = by.get(r["status"], 0) + 1

    def share(rs):
        return {"points": len(rs),
                "in_band": sum(r["status"] == "in_band" for r in rs)}
    return rows, {
        "points": len(rows), "by_status": by, "compared": len(scored),
        "matched": share([r for r in scored if r["basis"] == "matched"]),
        "all_corners": share([r for r in scored
                              if r["basis"] == "all_corners"]),
        "dies": sorted({str(r["die"]) for r in scored if "die" in r})}


# --------------------------------------------------------------- the re-fit
def _interp(tab, x):
    for (x0, y0), (x1, y1) in zip(tab, tab[1:]):
        if x0 <= x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return None


def _crossing(tab, y, what):
    for (x0, y0), (x1, y1) in zip(tab, tab[1:]):
        if min(y0, y1) <= y <= max(y0, y1) and y0 != y1:
            return x0 + (x1 - x0) * (y - y0) / (y1 - y0)
    raise checklib.CheckError(f"{what} never reaches {y:g}, so there is no "
                              "slope to fit there")


def _slope(pts):
    n = len(pts)
    mx, my = sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n
    sxx = sum((x - mx) ** 2 for x, _ in pts)
    return sum((x - mx) * (y - my) for x, y in pts) / sxx


def _dig(data, dotted, what):
    if not isinstance(dotted, str):
        raise checklib.CheckError(f"{what}: {dotted!r} is not a dotted name")
    for k in dotted.split("."):
        if not isinstance(data, dict) or k not in data:
            raise checklib.CheckError(f"{what} has no {dotted}")
        data = data[k]
    return data


def _table(raw, what):
    if not isinstance(raw, list) or not all(
            isinstance(p, (list, tuple)) and len(p) == 2 and all(map(is_num, p))
            for p in raw):
        raise checklib.CheckError(f"{what} is not a list of [x, y] numbers")
    tab = sorted((float(x), float(y)) for x, y in raw)
    if len({x for x, _ in tab}) != len(tab):
        raise checklib.CheckError(f"{what} gives one x twice: average repeats "
                                  "or fit each die in its own entry")
    return tab


def refit(entry: dict, ws: Path) -> dict:
    """One model parameter from lab data against the simulated calibration.

    A table entry fits the slope dy/dx where the curve crosses at_y (Kvco at
    100 MHz), by least squares over the lab points within window_x of the
    lab's own crossing. The calibration's slope is taken at its own crossing
    over the same offsets, so spacing and curvature cancel in the ratio. The
    calibration file is only read: feeding a delta back is a design change.

    `in_tolerance` is lab_over_model within `within` of 1, so a sign or unit
    slip can't pass either."""
    name, tol = entry.get("name"), entry.get("within", REFIT_TOL)
    if not all(isinstance(v, str) and v for v in (name, entry.get("cal"))):
        raise checklib.CheckError("a refit entry needs `name` and `cal`")
    if not is_num(tol) or not 0 < tol < 1:
        raise checklib.CheckError(f"refit {name}: within must be above 0 and "
                                  "below 1")

    def result(lab, model, **kw):
        ratio = lab / model
        return {"name": name, "lab": lab, "model": model, "lab_over_model": ratio,
                "within": tol, "in_tolerance": abs(ratio - 1) <= tol, **kw}
    root, cal_path = Path(ws).resolve(), (Path(ws) / entry["cal"]).resolve()
    if not cal_path.is_relative_to(root):
        raise checklib.CheckError(f"refit {name}: cal is outside the workspace")
    cal = _load(cal_path, "calibration")
    if "key" in entry:
        ref, lab = _dig(cal, entry["key"], entry["cal"]), entry.get("value")
        if not is_num(ref) or not is_num(lab) or not ref:
            raise checklib.CheckError(f"refit {name}: `key` and `value` must "
                                      "both be numbers, and the key not 0")
        return result(lab, ref)
    if not entry.get("table") or not is_num(entry.get("at_y")):
        raise checklib.CheckError(f"refit {name} needs `key` and `value`, or "
                                  "`table`, `at_y` and `points`")
    y, win = float(entry["at_y"]), entry.get("window_x", 0.25)
    if not is_num(win) or win <= 0:
        raise checklib.CheckError(f"refit {name}: window_x must be above 0")
    ref_tab = _table(_dig(cal, entry["table"], entry["cal"]), entry["table"])
    lab_tab = _table(entry.get("points"), f"refit {name} points")
    x_lab = _crossing(lab_tab, y, f"refit {name}: the lab curve")
    x_ref = _crossing(ref_tab, y, f"refit {name}: the calibration")
    lab_pts, ref_pts = [], []
    for x, v in lab_tab:
        if abs(x - x_lab) > win + 1e-12:
            continue
        r = _interp(ref_tab, x_ref + (x - x_lab))
        if r is not None:
            lab_pts.append((x, v))
            ref_pts.append((x, r))
    if len(lab_pts) < 3:
        raise checklib.CheckError(
            f"refit {name}: {len(lab_pts)} lab points within {win:g} of the "
            "crossing, 3 needed: measure more or widen window_x")
    k_lab, k_ref = _slope(lab_pts), _slope(ref_pts)
    if not k_ref:
        raise checklib.CheckError(f"refit {name}: the calibration is flat there")
    return result(k_lab, k_ref, at_y=y, x_lab=x_lab, x_model=x_ref,
                  points_used=len(lab_pts))


def runs(ws: Path) -> list[Path]:
    return sorted(p.parent for p in Path(ws).glob("silicon/*/measures.json"))
