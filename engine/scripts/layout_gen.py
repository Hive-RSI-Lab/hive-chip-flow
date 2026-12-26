#!/usr/bin/env python
"""layout_gen.py - run a block's layout generator (docs/design.md 1.3, 5,
"### M9."; docs/spikes/glayout.md).

    layout_gen.py --workspace DIR [--block NAME] [--corners] [--out FILE]

Layout is code (docs/design.md 5): imports `layout/gen_<block>.py`'s own
`generate() -> gf.Component` (gLayout's adapter is not used - the spike
found it does not run on the image's gdsfactory 9.51; the fallback is
generator code written directly against gdsfactory with the GF180 PDK's
own primitive cells, engine/lib/layoutlib.py's `gf180_cells()`) and writes
`layout/<block>.gds` plus an abstract (`layout/<block>.abstract.json`: pin
labels and their position, for macro use downstream - docs/design.md 5).

`build()` is what check_analog_drc.py/check_analog_lvs.py/check_pex_sim.py
import directly (gate.py's own dispatch pattern: import the sibling module,
call its function, never re-shell out to a second interpreter) - each of
those three gates needs a FRESH GDS from the CURRENT generator source
every run, because the generator is the source of truth a layout-fixer
edits, never the GDS (docs/design.md 5). No grid-snap happens here beyond
what each generator's own `layoutlib.finalize()` call already did - adding
a second, blanket snap on top would silently fix a generator's own
off-grid bug, which is exactly the class of bug DRC exists to catch.

Size corners: sizing/sizing.yaml says how far a tuner may move each size,
and a generator can refuse a size inside those bounds. `sizing_corners()`
draws the block in scratch copies with one size at a time at its min and its
max (every value of a count, `grid: 1`), the others at their value. One it
cannot draw is a `sizing_corner_not_drawable` error with the size, the value
and the generator's own message. check_analog_drc.py runs it on every pass;
`--corners` runs it here alone. The scratch copy has the changed sizing.yaml
and, where the generator types the size as a module constant (`C1_W` for
c1_w), that constant changed too, as long as it holds the size's present
value. A corner that changes nothing in the drawing was not tried: it is
listed under `not_tried` with the reason, never counted as drawn, and is a
`sizing_corner_not_tried` warning.

CLI/exit contract: checklib's own. A bare generation run has no
"violations" to report, so it follows the plainer check_env.py shape (JSON
to stdout/--out, exit 0 ok, 2 error); `--corners` can also exit 1.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import importlib.util
import json
import math
import shutil
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ENGINE = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ENGINE / "lib"))
import checklib  # noqa: E402
import layoutlib  # noqa: E402
from checklib import CheckError  # noqa: E402

SCRIPT = "layout_gen"


def block_of(ws: Path, explicit: str | None) -> str:
    if explicit:
        return explicit
    state_path = ws / "state.json"
    if state_path.is_file():
        data = checklib.load_json(state_path, "state.json")
        block = data.get("block")
        if block:
            return block
    raise CheckError(
        "cannot tell which block this is: give --block, or run inside a "
        "workspace whose state.json carries 'block'")


def load_generator(ws: Path, block: str):
    gen_path = ws / "layout" / f"gen_{block}.py"
    if not gen_path.is_file():
        raise CheckError(
            f"no layout generator at {gen_path} - a missing generator is a "
            "refusal, never a pass")
    # engine/lib on sys.path BEFORE importing the generator module, so its
    # own `import layoutlib` resolves here regardless of where gen_<block>.py
    # physically sits (the real corpus tree, or a faults.py scratch copy
    # under a tempdir with no engine/ alongside it at all).
    if str(ENGINE / "lib") not in sys.path:
        sys.path.insert(0, str(ENGINE / "lib"))
    mod_name = f"gen_{block}_{abs(hash(str(gen_path)))}"
    spec = importlib.util.spec_from_file_location(mod_name, gen_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if not hasattr(mod, "generate"):
        raise CheckError(f"{gen_path} has no generate() function")
    return mod


def write_abstract(gds_path: Path, topcell: str, out_path: Path) -> dict:
    """Every text label on the WRITTEN GDS becomes one pin entry - the
    abstract a macro placement (M10's LibreLane macro, docs/design.md 5)
    or an LVS reference would read pin names/positions from without
    re-running the generator. Reads the GDS back with plain klayout.db
    (not gdsfactory's Component/kcl wrapper) - the same pattern
    layoutlib.parse_drc_rdb's callers use elsewhere in this module,
    because kcl's own higher-level layer registration does not agree with
    a layer only ever touched through add_text_label()'s raw kdb.Text
    insert."""
    import klayout.db as kdb

    layout = kdb.Layout()
    layout.read(str(gds_path))
    cell = layout.cell(topcell)
    if cell is None:
        raise CheckError(f"{gds_path} has no cell named {topcell!r}")
    pins = []
    for (layer, datatype), name in (
        (layoutlib.GF180_LAYER["metal1_label"], "metal1"),
        (layoutlib.GF180_LAYER["metal2_label"], "metal2"),
    ):
        li = layout.find_layer(layer, datatype)
        if li is None:
            continue
        # generate()'s own layoutlib.finalize() already flattens the whole
        # design, so the topcell holds every
        # shape directly - a plain top-level shape iterator is enough, no
        # instance-transform composition needed.
        it = cell.shapes(li).each()
        for s in it:
            if s.is_text():
                pins.append({"name": s.text_string, "layer": name,
                            "x": round(s.text_dtrans.disp.x, 4),
                            "y": round(s.text_dtrans.disp.y, 4)})
    bbox = cell.dbbox()
    abstract = {
        "cell": topcell,
        "bbox_um": [round(bbox.left, 4), round(bbox.bottom, 4),
                    round(bbox.right, 4), round(bbox.top, 4)],
        "pins": sorted(pins, key=lambda p: p["name"]),
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(abstract, indent=1), encoding="utf-8")
    return abstract


def build(ws: Path, block: str | None = None):
    """Returns (gds_path, topcell_name, abstract_path, abstract_dict).
    Imported directly by check_analog_drc.py/check_analog_lvs.py/
    check_pex_sim.py - each calls this fresh rather than trusting a GDS
    already on disk."""
    block = block_of(ws, block)
    layout_dir = ws / "layout"
    layout_dir.mkdir(parents=True, exist_ok=True)
    gds_path = layout_dir / f"{block}.gds"
    # A generator (or gdsfactory/glayout under it) that print()s would put
    # text ahead of the caller's JSON on stdout; send it to stderr instead.
    with contextlib.redirect_stdout(sys.stderr):
        mod = load_generator(ws, block)
        comp = mod.generate()
        comp.write_gds(str(gds_path))
    abstract_path = layout_dir / f"{block}.abstract.json"
    abstract = write_abstract(gds_path, comp.name, abstract_path)
    return gds_path, comp.name, abstract_path, abstract


def _number(value) -> float:
    if isinstance(value, bool) or not math.isfinite(float(value)):
        raise ValueError(value)
    return float(value) if isinstance(value, str) else value


def read_sizing(path: Path) -> dict | None:
    """sizing.yaml as {name: {value, min, max, ...}} with those three as
    numbers, or None when the block has no such file. A size whose range
    cannot be read is a refusal: its corners could not be tried."""
    import yamlio
    if not path.is_file():
        return None
    data = yamlio.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise CheckError(f"{path} must be a mapping of "
                         "{name: {value, min, max}}")
    for name, spec in data.items():
        try:
            # YAML 1.1 reads 4e-06 (no dot) as text, so convert.
            spec.update({k: _number(spec[k]) for k in
                         ("value", "min", "max", "grid", "ratio_step")
                         if k in spec or k in ("value", "min", "max")})
        except (AttributeError, KeyError, TypeError, ValueError):
            raise CheckError(f"{path}: {name!r} needs a number for each of "
                             "value, min and max (and grid or ratio_step "
                             "where given), or its corners cannot be drawn")
        if spec["min"] > spec["max"]:
            raise CheckError(f"{path}: {name!r} has min {spec['min']!r} "
                             f"above max {spec['max']!r}")
        if "ratio_of" in spec and spec["ratio_of"] not in data:
            raise CheckError(f"{path}: {name!r} has ratio_of "
                             f"{spec['ratio_of']!r}, which is no size in it")
    return data


def _is_count(spec: dict) -> bool:
    """A count (m, nf) rather than a width or length in metres."""
    return spec["value"] >= 1 or (spec.get("grid") or 0) >= 1


def _is_length(spec: dict) -> bool:
    """A size in metres: not a count, and under a centimetre. Something else
    in the file (a voltage of 0.9) keeps its own number."""
    return not _is_count(spec) and abs(spec["value"]) < 0.01


def drawn_value(spec: dict, value: float):
    """`value` as a generator types it: a count as it is, metres as um."""
    if not _is_length(spec):
        return int(value) if float(value).is_integer() else value
    return float(f"{value * 1e6:.9g}")


def corner_values(spec: dict) -> list:
    """min and max; for a count, every step of its grid between them."""
    lo, hi, grid = spec["min"], spec["max"], spec.get("grid")
    if _is_count(spec) and grid:
        first, last = math.ceil(lo / grid - 1e-9), math.floor(hi / grid + 1e-9)
        return [k * grid for k in range(first, last + 1)]
    return [lo] if lo == hi else [lo, hi]


class _SetConstants(ast.NodeTransformer):
    """Rewrite module-level constants (`A = 1.0`, `A: float = 1.0`,
    `A, B = 1.0, 2.0`), leaving everything inside a function or class.
    `values` is {name: [(old, new), ...]}: a constant that holds none of the
    old values is something else that shares the size's name, so it stays;
    `A = B = 1.0` stays too, since B is not the size."""

    def __init__(self, values: dict):
        self.values = values

    def _value(self, target, old):
        if isinstance(target, ast.Name) and isinstance(old, ast.Constant) \
                and type(old.value) in (int, float):
            for was, new in self.values.get(target.id, ()):
                if math.isclose(old.value, was, rel_tol=1e-6):
                    return ast.Constant(new)
        elif isinstance(target, (ast.Tuple, ast.List)) \
                and isinstance(old, (ast.Tuple, ast.List)) \
                and len(target.elts) == len(old.elts):
            old.elts = [self._value(t, o)
                        for t, o in zip(target.elts, old.elts)]
        return old

    def visit_Assign(self, node):
        if len(node.targets) == 1:
            node.value = self._value(node.targets[0], node.value)
        return node

    def visit_AnnAssign(self, node):
        if node.value is not None:
            node.value = self._value(node.target, node.value)
        return node

    def _leave(self, node):
        return node

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _leave


def _drawing(comp) -> tuple:
    """What a drawing looks like, to tell whether a size changed it: per
    layer, the shape count, area, perimeter and bounding box."""
    import klayout.db as kdb
    cell = comp.kdb_cell
    layout = cell.layout()
    out = []
    for li in layout.layer_indexes():
        region = kdb.Region(cell.begin_shapes_rec(li))
        region.merged_semantics = False
        if not region.is_empty():
            info = layout.get_info(li)
            out.append((info.layer, info.datatype, region.count(),
                        region.area(), region.perimeter(),
                        str(region.bbox())))
    return tuple(sorted(out))


@contextlib.contextmanager
def _own_imports(*folders: Path):
    """Import modules of `folders` anew inside the block and forget them
    after it: Python would hand the next draw the last one's helper module.
    Whatever was imported from them before comes back, and so does
    sys.path. A folder without __init__.py has a __path__ and no __file__.
    Thousands of modules are loaded and Path is slow to compare, so the
    folder's name is looked for in the file name first."""
    def inside():
        return {n: m for n, m in list(sys.modules.items())
                if any(d.name in f and Path(f).is_relative_to(d)
                       for d in folders
                       for f in [getattr(m, "__file__", None),
                                 *getattr(m, "__path__", ())] if f)}
    before, path = inside(), list(sys.path)
    for name in before:
        del sys.modules[name]
    try:
        yield
    finally:
        for name in inside():
            del sys.modules[name]
        sys.modules.update(before)
        sys.path[:] = path


def _draw_copy(ws: Path, block: str, root: Path, sizing: dict | None,
               constants: dict) -> tuple:
    """Draw the block from a new copy of its workspace under `root` with
    `sizing` as its sizing.yaml and `constants` set in its generator; the
    block's own files stay as they are. Only layout/ and sizing/ are copied,
    the rest is linked. Each draw needs its own folder: Python would reuse
    the compiled generator of a folder rewritten within the same second."""
    copy = Path(tempfile.mkdtemp(prefix="corner_", dir=root))
    for entry in ws.iterdir():
        if entry.name not in ("layout", "sizing"):
            (copy / entry.name).symlink_to(entry.resolve())
    for sub in ("layout", "sizing"):
        if (ws / sub).is_dir():
            shutil.copytree(ws / sub, copy / sub, ignore=shutil.ignore_patterns(
                f"{block}.gds", "__pycache__"))
    if sizing is not None:
        from optimise import write_sizing_yaml
        write_sizing_yaml(copy / "sizing" / "sizing.yaml", sizing)
    if constants:
        gen = copy / "layout" / f"gen_{block}.py"
        tree = _SetConstants(constants).visit(
            ast.parse(gen.read_text(encoding="utf-8")))
        gen.write_text(ast.unparse(ast.fix_missing_locations(tree)),
                       encoding="utf-8")
    import gdsfactory as gf
    with contextlib.redirect_stdout(sys.stderr), _own_imports(ws, copy):
        try:
            return _drawing(load_generator(copy, block).generate())
        finally:
            # Cells of earlier draws stay in gdsfactory's one layout and make
            # each next draw slower.
            gf.clear_cache()


def _constants(sizing: dict, moved: dict) -> dict:
    """What _SetConstants needs to set each moved size's constant, whether
    the generator types it in um or in metres."""
    return {n.upper(): [(drawn_value(sizing[n], sizing[n]["value"]),
                         drawn_value(sizing[n], v)),
                        (sizing[n]["value"], v)]
            for n, v in moved.items()}


def sizing_corners(ws: Path, block: str | None = None) -> tuple[dict, list]:
    """(facts, violations) of drawing the block at each corner of
    sizing.yaml's bounds, one size at a time; see the module docstring. A
    bound off a size's `grid` is tried at the nearest value on it, and a
    size tied to another (`ratio_of`) moves with it, as optimise.snap does
    for a tuner."""
    from optimise import snap
    ws = Path(ws).resolve()
    block = block_of(ws, block)
    sizing = read_sizing(ws / "sizing" / "sizing.yaml")
    if not sizing:
        return {"drawn": 0, "refused": 0,
                "not_tried": {"*": "the block has no sizing/sizing.yaml"
                              if sizing is None else
                              "sizing/sizing.yaml names no size"}}, []
    drawn, refused, not_tried, violations = 0, 0, {}, []

    def finding(severity, kind, name, msg, **extras):
        spec = sizing[name]
        violations.append(checklib.violation(
            "analog_drc", severity, "sizing/sizing.yaml", block, kind,
            [name], msg, SCRIPT, parameter=name, min=spec["min"],
            max=spec["max"], **extras))

    with tempfile.TemporaryDirectory(prefix="sizing_corners_") as tmp:
        root = Path(tmp).resolve()

        def draw(moved: dict):
            trial = {n: {**s, "value": moved.get(n, s["value"])}
                     for n, s in sizing.items()}
            return _draw_copy(ws, block, root, trial,
                              _constants(sizing, moved))

        try:
            nominal = _draw_copy(ws, block, root, None, {})
        except Exception as e:
            raise CheckError(
                f"the block does not draw from a copy of its workspace, so "
                f"its size corners were not tried: {type(e).__name__}: {e} - "
                "a generator may read only its own workspace and engine/lib")
        # The drawing with every size but the tried one moved, so that only
        # the tried one's own effect counts. None: it does not draw.
        without = {(): nominal}

        def drawn_without(others: dict):
            key = tuple(sorted(others.items()))
            if key not in without:
                try:
                    without[key] = draw(others)
                except (MemoryError, OSError):
                    raise
                except Exception:
                    without[key] = None
            return without[key]

        for name, spec in sizing.items():
            unit = " um" if _is_length(spec) else ""
            untied, same, moves = [], [], False
            for bound in corner_values(spec):
                trial = {n: dict(s) for n, s in sizing.items()}
                trial[name]["value"] = bound
                trial = snap(trial)
                if trial is None:
                    untied.append(f"{drawn_value(spec, bound)}{unit}")
                    continue
                # snap gives floats; a count stays the int it was
                moved = {n: int(s["value"])
                         if isinstance(sizing[n]["value"], int)
                         and float(s["value"]).is_integer() else s["value"]
                         for n, s in trial.items()
                         if s["value"] != sizing[n]["value"]}
                if name not in moved:
                    continue        # the block's own value, drawn already
                moves = True
                value = moved[name]
                shown = f"{drawn_value(spec, value)}{unit}"
                try:
                    look = draw(moved)
                    changed = look != drawn_without(
                        {n: v for n, v in moved.items() if n != name})
                except (MemoryError, OSError) as e:
                    raise CheckError(f"{name} = {shown} could not be tried: "
                                     f"{type(e).__name__}: {e}")
                except Exception as e:
                    refused += 1
                    why = " ".join(str(e).split()) or "no message"
                    finding("error", "sizing_corner_not_drawable", name,
                            f"{name} = {shown} is inside its bounds "
                            f"({drawn_value(spec, spec['min'])} to "
                            f"{drawn_value(spec, spec['max'])}{unit}), and "
                            f"the generator cannot draw it: "
                            f"{type(e).__name__}: {why[:300]}", value=value)
                    continue
                if changed:
                    drawn += 1
                else:
                    same.append(shown)
            reasons = []
            if untied:
                reasons.append(f"at {', '.join(untied)} no size tied to it "
                               "by ratio_of fits its own bounds")
            if same:
                reasons.append(
                    f"{', '.join(same)} changes nothing in the drawing: "
                    f"gen_{block}.py must use the size, from "
                    "sizing/sizing.yaml or from a constant "
                    f"{name.upper()} = "
                    f"{drawn_value(spec, spec['value'])} at module level")
            if reasons:
                not_tried[name] = "; ".join(reasons)
                finding("warning", "sizing_corner_not_tried", name,
                        f"{name} was not drawn at every corner of its "
                        f"bounds: {not_tried[name]}")
            elif not moves:
                not_tried[name] = "its bounds allow no value but its own"
    return {"drawn": drawn, "refused": refused,
            "not_tried": not_tried}, violations


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workspace", required=True, help="block workspace")
    ap.add_argument("--block", help="override state.json's 'block'")
    ap.add_argument("--corners", action="store_true",
                    help="also draw it at each size's min and max")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)

    ws = Path(args.workspace).resolve()
    gds_path, topcell, abstract_path, abstract = build(
        ws, args.block)
    payload = {
        "script": SCRIPT, "status": "pass",
        "gds": str(gds_path.relative_to(ws)),
        "topcell": topcell,
        "abstract": str(abstract_path.relative_to(ws)),
        "pins": [p["name"] for p in abstract["pins"]],
    }
    if args.corners:
        facts, violations = sizing_corners(ws, args.block)
        payload = checklib.report(
            SCRIPT, ws / "layout", violations, sizing_corners=facts,
            **{k: v for k, v in payload.items() if k not in ("script", "status")})
    return payload, args.out


def main(argv=None) -> int:
    return checklib.cli_wrap(SCRIPT, lambda: run(argv), argv)


if __name__ == "__main__":
    raise SystemExit(main())
