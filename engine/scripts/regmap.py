#!/usr/bin/env python
"""regmap.py - generate a block's register map from its SystemRDL (#95).

    regmap.py --workspace DIR [--out FILE]

Reads spec/spec.yaml's `regmap: rtl/<file>.rdl`, compiles it with
systemrdl-compiler, and writes everything that must agree with it
(engine/lib/regmaplib.py has the bus, the field kinds and the hash rule):

    rtl/<map>.v                  register block, plain Verilog-2005
    tb/regmap/test_<map>.py      cocotb tests under the auto requirement
                                 REGMAP-<MAP>, which check_sim runs
    reports/<map>.h              C header (PeakRDL-cheader), plus one
                                 <MAP>__<REG>_OFFSET define per register
    reports/regmap.md            the register table

The .v and the tests carry the .rdl's hash and their own: check_lint and
check_sim fail a hand edit (`regmap_hand_edited`) or an .rdl changed since
(`regmap_stale`). Change the .rdl and run this again instead.

The PeakRDL packages are installed on first use into a cache outside the
toolchain image (regmaplib.ensure_deps) and put on this process's sys.path
only.

CLI/exit contract: checklib's (JSON to stdout or --out, exit 0 written,
1 findings (the .rdl uses something the template does not have), 2 error
with a remediation string).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE / "lib"))
import checklib  # noqa: E402
import regmaplib  # noqa: E402
import speclib  # noqa: E402

SCRIPT = "regmap"
SPEC_REL = "spec/spec.yaml"
EDA_BIN = ENGINE.parent / "bin" / "eda"


def c_header(rdl: Path, model: dict) -> str:
    """PeakRDL-cheader's header for the .rdl, with offset defines added
    (cheader gives field masks and a packed struct, no offsets)."""
    import tempfile
    from peakrdl_cheader.exporter import CHeaderExporter
    rdlc = regmaplib.compiler()
    rdlc.compile_file(str(rdl))
    root = rdlc.elaborate()
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / f"{model['name']}.h"
        CHeaderExporter().export(root, str(out))
        text = out.read_text(encoding="utf-8")
    pre = model["name"].upper()
    defs = [f"// offsets from {pre}'s base, added by engine/scripts/regmap.py"]
    defs += [f"#define {pre}__{r['name'].upper()}_OFFSET {r['offset']:#x}"
             for r in model["regs"]]
    anchor = "#include <assert.h>\n"
    block = "\n".join(defs) + "\n"
    if anchor in text:
        return text.replace(anchor, anchor + "\n" + block, 1)
    return text + "\n" + block


def generate(ws: Path, deps: Path | None = None) -> dict:
    spec = speclib.load_spec(ws / SPEC_REL)
    bad = regmaplib.lint_regmap_key(spec)
    if bad:
        raise regmaplib.RegmapError(bad)
    rel = regmaplib.spec_regmap(spec)
    if rel is None:
        raise regmaplib.RegmapError(
            f"{SPEC_REL} has no `regmap:` key: add `regmap: rtl/<name>.rdl`")
    rdl = ws / rel
    if not rdl.is_file():
        raise regmaplib.RegmapError(f"spec.yaml regmap names {rel}, which "
                                    "does not exist")
    if deps is None:
        deps = regmaplib.ensure_deps(EDA_BIN)
    if str(deps) not in sys.path:
        sys.path.insert(0, str(deps))
    model = regmaplib.elaborate(rdl)
    rdl_text = rdl.read_text(encoding="utf-8")
    paths = regmaplib.generated_paths(model["name"])
    files = {
        paths["rtl"]: regmaplib.with_header(
            regmaplib.render_verilog(model), rel, rdl_text, "//"),
        paths["tb"]: regmaplib.with_header(
            regmaplib.render_tests(model, rel), rel, rdl_text, "#"),
        paths["header"]: c_header(rdl, model),
        paths["md"]: regmaplib.render_markdown(model, rel),
    }
    for frel, text in files.items():
        p = ws / frel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return {"model": model, "written": sorted(files),
            "requirement": regmaplib.auto_req_id(model["name"])}


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workspace", required=True, help="block workspace")
    ap.add_argument("--out", help="write result JSON here instead of stdout")
    args = ap.parse_args(argv)
    ws = Path(args.workspace)
    try:
        facts = generate(ws)
    except regmaplib.RegmapError as exc:
        spec_rel = SPEC_REL
        v = checklib.violation(SCRIPT, "error", spec_rel, None,
                               "regmap_unsupported", [], str(exc), SCRIPT)
        return checklib.report(SCRIPT, ws / SPEC_REL, [v]), args.out
    return checklib.report(SCRIPT, ws / SPEC_REL, [], **facts), args.out


def main(argv=None) -> int:
    return checklib.cli_wrap(SCRIPT, lambda: run(argv), argv)


if __name__ == "__main__":
    raise SystemExit(main())
