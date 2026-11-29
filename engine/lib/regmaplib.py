"""regmaplib.py - register maps from one SystemRDL file (issue #95).

A block whose spec.yaml carries `regmap: rtl/<file>.rdl` keeps its control
and status registers in that one file. engine/scripts/regmap.py reads it
with PeakRDL's SystemRDL compiler (systemrdl-compiler) and writes, beside
it, everything that must agree with it:

    rtl/<map>.v                  the register block, plain Verilog-2005
    tb/regmap/test_<map>.py      cocotb tests, one per register, plus one
                                 for an unmapped address when there is one
    reports/<map>.h              the C header (PeakRDL-cheader)
    reports/regmap.md            the register table

<map> is the .rdl's top addrmap name, which is also the Verilog module
name. The register block is chip-flow's own template, not PeakRDL-regblock:
regblock writes SystemVerilog with unpacked structs, which Icarus (the sim
gate's simulator) refuses ("sorry: Unpacked structs not supported"), and
the lint gate counts an Icarus refusal as a finding.

The block's bus is a simple one, so an SPI front end or a TT uio port can
drive it directly:

    clk, rst            rst active high, synchronous (the corpus convention)
    addr [AW-1:0]       byte address, the .rdl's own offsets
    wdata, wr_en        a write lands on the clk edge wr_en is high
    rdata               combinational from addr; 0 at an unmapped address

Field kinds (anything else is refused with the field named):

    rw     sw=rw, hw=r|na           storage; output <reg>_<field>
    wo     sw=w,  hw=r|na           storage, reads 0; output <reg>_<field>
    ro     sw=r,  hw=w              input <reg>_<field>, read live
    const  sw=r,  hw=na             reads its reset value
    w1c    sw=rw, onwrite=woclr,    storage; input <reg>_<field>_set sets
           hwset                    bits (set wins over a clear in the same
                                    cycle); writing 1 clears; output
                                    <reg>_<field>

Every register has one width, 8, 16 or 32 bits, the bus width.

Hand edits. Each generated .v and test file starts with a header naming
the .rdl, the sha256 of the .rdl it came from and the sha256 of the rest of
the file. check_generated() recomputes both: a body that no longer matches
its hash is `regmap_hand_edited`, an .rdl that changed since is
`regmap_stale`, a file that is missing is `regmap_not_generated`. The lint
gate checks the RTL, the sim gate the tests; both are errors.

The tests are tagged with an auto requirement, `REGMAP-<MAP>` (auto_req_id),
which the sim gate requires whenever the spec has a regmap, so deleting
or skipping them fails sim. They run in a cocotb regression of their own
with the register block as the top level, since the block is usually a
submodule of the spec's top.

PeakRDL itself is not in the toolchain image: ensure_deps() installs the
pinned versions below with `eda python3 -m pip install --target` into a
cache beside precheck's (ttlib._pydeps_cache_root), never into the image,
and only regmap.py puts that directory on its sys.path (its antlr4 runtime
differs from the one the image's nl2bench wants). systemrdl-compiler is MIT;
PeakRDL-cheader is LGPL-3.0 and is used as an unmodified library.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

PINS = ("systemrdl-compiler==1.33.0", "peakrdl-cheader==1.2.0")
BUS_WIDTHS = (8, 16, 32)
KINDS = ("rw", "wo", "ro", "const", "w1c")
HEADER_TAG = "chip-flow regmap:"
TB_SUBDIR = "tb/regmap"
REPORT_MD = "reports/regmap.md"


class RegmapError(Exception):
    """The .rdl cannot be turned into a register block (a field kind the
    template does not have, mixed register widths, a bad spec key)."""


# --------------------------------------------------------------------- spec
def spec_regmap(spec: dict) -> str | None:
    """The spec's `regmap` path (workspace-relative), or None."""
    v = spec.get("regmap")
    return v if isinstance(v, str) and v.strip() else None


def lint_regmap_key(spec: dict) -> str | None:
    """None when `regmap` is absent or well formed, else what is wrong."""
    if "regmap" not in spec:
        return None
    v = spec.get("regmap")
    if not isinstance(v, str) or not v.strip():
        return "'regmap' must be a workspace-relative path to a .rdl file"
    p = Path(v)
    if p.is_absolute() or ".." in p.parts:
        return f"'regmap' {v!r} must be relative to the workspace, no '..'"
    if p.suffix != ".rdl":
        return f"'regmap' {v!r} must name a SystemRDL .rdl file"
    if not p.parts or p.parts[0] != "rtl":
        return f"'regmap' {v!r} must live under rtl/ (rtl/<name>.rdl)"
    return None


def auto_req_id(name: str) -> str:
    return "REGMAP-" + name.upper()


def generated_paths(name: str) -> dict[str, str]:
    return {"rtl": f"rtl/{name}.v", "tb": f"{TB_SUBDIR}/test_{name}.py",
            "header": f"reports/{name}.h", "md": REPORT_MD}


# ------------------------------------------------------------------- deps
def deps_dir() -> Path:
    import ttlib  # engine/lib, beside this module
    return ttlib._pydeps_cache_root().parent / "regmap-pydeps"


def ensure_deps(eda_bin: Path) -> Path:
    """The directory holding the pinned PeakRDL packages, installed on
    first use (and again when PINS change: the marker holds them)."""
    cache = deps_dir()
    marker = cache / ".ok"
    want = "\n".join(PINS) + "\n"
    if marker.is_file() and marker.read_text(encoding="utf-8") == want:
        return cache
    cache.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [str(eda_bin), "python3", "-m", "pip", "install", "--no-input",
         "--upgrade", "--target", str(cache), *PINS],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"could not install PeakRDL ({', '.join(PINS)}) "
                          f"into {cache}: {proc.stderr[-2000:]}")
    marker.write_text(want, encoding="utf-8")
    return cache


# -------------------------------------------------------------- elaborate
def _prop(node, name):
    """A property's value, or None for one this systemrdl version does
    not know."""
    try:
        return node.get_property(name)
    except LookupError:
        return None


def _field_kind(f) -> str:
    """One of KINDS for a systemrdl FieldNode, or RegmapError."""
    from systemrdl.rdltypes import AccessType, OnWriteType
    sw, hw = f.get_property("sw"), f.get_property("hw")
    onwrite, onread = f.get_property("onwrite"), f.get_property("onread")
    hwset, hwclr = f.get_property("hwset"), f.get_property("hwclr")
    where = f.get_path()
    extras = [p for p in ("singlepulse", "swmod", "swacc", "counter",
                          "intr", "hwenable", "hwmask", "we", "wel",
                          "swwe", "swwel", "paritycheck")
              if _prop(f, p)]
    if extras or hwclr or onread is not None:
        what = extras + (["hwclr"] if hwclr else []) + \
            ([f"onread={onread.name}"] if onread is not None else [])
        raise RegmapError(f"{where}: {', '.join(what)} is not supported by "
                          "chip-flow's register template (rw, wo, ro, const, "
                          "w1c only)")
    if onwrite == OnWriteType.woclr:
        if sw == AccessType.rw and hwset:
            return "w1c"
        raise RegmapError(f"{where}: onwrite=woclr needs sw=rw and hwset "
                          "(a w1c flag hardware sets)")
    if onwrite is not None:
        raise RegmapError(f"{where}: onwrite={onwrite.name} is not supported "
                          "(only woclr, for a w1c flag)")
    if hwset:
        raise RegmapError(f"{where}: hwset without onwrite=woclr is not "
                          "supported")
    if sw == AccessType.rw and hw in (AccessType.r, AccessType.na):
        return "rw"
    if sw == AccessType.w and hw in (AccessType.r, AccessType.na):
        return "wo"
    if sw == AccessType.r and hw == AccessType.w:
        return "ro"
    if sw == AccessType.r and hw == AccessType.na:
        return "const"
    raise RegmapError(f"{where}: sw={sw.name}, hw={hw.name} is not supported "
                      "(rw: sw=rw hw=r|na; wo: sw=w hw=r|na; ro: sw=r hw=w; "
                      "const: sw=r hw=na; w1c: sw=rw onwrite=woclr hwset)")


def compiler():
    """An RDLCompiler that knows PeakRDL-cheader's user properties
    (is_signed, intwidth, fracwidth): its exporter reads them on every
    field, and an .rdl may set them for the C header's sake."""
    from systemrdl import RDLCompiler
    from peakrdl_cheader.udps import ALL_UDPS
    rdlc = RDLCompiler()
    for u in ALL_UDPS:
        rdlc.register_udp(u)
    return rdlc


def elaborate(rdl_path: Path) -> dict:
    """The register model of an .rdl (systemrdl-compiler must be
    importable): {name, width, addr_width, regs: [{name, offset, desc,
    fields: [{name, lsb, width, kind, reset, desc}]}]}."""
    from systemrdl import RDLCompileError
    from systemrdl.node import RegNode
    rdlc = compiler()
    try:
        rdlc.compile_file(str(rdl_path))
        root = rdlc.elaborate()
    except RDLCompileError as exc:
        raise RegmapError(f"{rdl_path} does not compile: {exc}") from exc
    top = root.top
    regs = []
    for node in top.descendants(unroll=True):
        if not isinstance(node, RegNode):
            continue
        if node.parent is not top:
            raise RegmapError(f"{node.get_path()}: registers must sit "
                              "directly in the top addrmap (no regfiles or "
                              "nested addrmaps)")
        fields = []
        for f in node.fields():
            reset = f.get_property("reset")
            if reset is not None and not isinstance(reset, int):
                raise RegmapError(f"{f.get_path()}: reset must be a "
                                  "constant")
            kind = _field_kind(f)
            fields.append({"name": f.inst_name, "lsb": f.lsb,
                           "width": f.width, "kind": kind,
                           "reset": int(reset or 0),
                           "desc": f.get_property("desc") or ""})
        regs.append({"name": _reg_name(node, top),
                     "offset": node.absolute_address - top.absolute_address,
                     "width": node.get_property("regwidth"),
                     "desc": node.get_property("desc") or "",
                     "fields": fields})
    if not regs:
        raise RegmapError(f"{rdl_path}: addrmap {top.inst_name} has no "
                          "registers")
    widths = {r["width"] for r in regs}
    if len(widths) != 1 or next(iter(widths)) not in BUS_WIDTHS:
        raise RegmapError(f"{rdl_path}: every register must have the same "
                          f"regwidth, one of {BUS_WIDTHS} (got "
                          f"{sorted(widths)})")
    width = widths.pop()
    for r in regs:
        del r["width"]
    model = {"name": top.inst_name, "width": width, "regs": regs}
    validate(model)
    return model


def _reg_name(node, top) -> str:
    name = node.inst_name
    if node.is_array:
        name += "".join(f"_{i}" for i in node.current_idx)
    return name


def validate(model: dict) -> None:
    """Refuse a model the template cannot render (also what a hand-built
    model in a test must satisfy)."""
    name = model["name"]
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise RegmapError(f"addrmap name {name!r} is not a Verilog name")
    w = model["width"]
    if w not in BUS_WIDTHS:
        raise RegmapError(f"bus width {w} is not one of {BUS_WIDTHS}")
    step = w // 8
    offsets, ports = set(), {"clk", "rst", "addr", "wdata", "wr_en", "rdata"}
    for r in model["regs"]:
        if r["offset"] % step:
            raise RegmapError(f"{r['name']} @ {r['offset']:#x} is not aligned "
                              f"to the {w}-bit bus")
        if r["offset"] in offsets:
            raise RegmapError(f"two registers at {r['offset']:#x}")
        offsets.add(r["offset"])
        if not r["fields"]:
            raise RegmapError(f"{r['name']} has no fields")
        for f in r["fields"]:
            if f["kind"] not in KINDS:
                raise RegmapError(f"{r['name']}.{f['name']}: kind "
                                  f"{f['kind']!r} not in {KINDS}")
            if f["reset"] >> f["width"]:
                raise RegmapError(f"{r['name']}.{f['name']}: reset "
                                  f"{f['reset']:#x} does not fit "
                                  f"{f['width']} bits")
            for p in _field_ports(r, f):
                if p[1] in ports:
                    raise RegmapError(f"port name {p[1]} is used twice")
                ports.add(p[1])


def addr_width(model: dict) -> int:
    top = max(r["offset"] for r in model["regs"]) + model["width"] // 8
    return max(1, (top - 1).bit_length())


# ------------------------------------------------------------------ render
def _rng(width: int) -> str:
    return f"[{width - 1}:0] " if width > 1 else ""


def _field_ports(r: dict, f: dict) -> list[tuple[str, str, int]]:
    """(dir, name, width) of the ports a field adds."""
    base = f"{r['name']}_{f['name']}"
    k = f["kind"]
    if k in ("rw", "wo"):
        return [("output", base, f["width"])]
    if k == "ro":
        return [("input", base, f["width"])]
    if k == "w1c":
        return [("output", base, f["width"]),
                ("input", base + "_set", f["width"])]
    return []


def _sl(f: dict) -> str:
    return f"[{f['lsb'] + f['width'] - 1}:{f['lsb']}]"


def _lit(width: int, v: int) -> str:
    return f"{width}'h{v:x}"


def render_verilog(model: dict) -> str:
    validate(model)
    name, w = model["name"], model["width"]
    aw = addr_width(model)
    ports = [("input", "clk", 1), ("input", "rst", 1), ("input", "addr", aw),
             ("input", "wdata", w), ("input", "wr_en", 1),
             ("output", "rdata", w)]
    for r in model["regs"]:
        for f in r["fields"]:
            ports += _field_ports(r, f)
    out = [f"module {name} ("]
    decl = []
    for d, n, pw in ports:
        kind = "reg " if n == "rdata" else "wire"
        decl.append(f"    {d:<6} {kind} {_rng(pw):<8}{n}")
    out.append(",\n".join(decl))
    out.append(");")
    out.append("")
    for r in model["regs"]:
        out.append(f"    localparam {_rng(aw)}ADDR_{r['name'].upper()} = "
                   f"{_lit(aw, r['offset'])};")
    out.append("")
    stored = False
    used_wdata: set[int] = set()
    for r in model["regs"]:
        sel = f"(wr_en && addr == ADDR_{r['name'].upper()})"
        for f in r["fields"]:
            k, fw = f["kind"], f["width"]
            base = f"{r['name']}_{f['name']}"
            if k not in ("rw", "wo", "w1c"):
                continue
            stored = True
            used_wdata.update(range(f["lsb"], f["lsb"] + fw))
            out.append(f"    // {r['name']}.{f['name']} ({k})")
            out.append(f"    reg {_rng(fw)}{base}_q;")
            out.append("    always @(posedge clk) begin")
            out.append(f"        if (rst) {base}_q <= {_lit(fw, f['reset'])};")
            if k == "w1c":
                out.append(f"        else {base}_q <= ({base}_q & ~({sel} ? "
                           f"wdata{_sl(f)} : {_lit(fw, 0)})) | {base}_set;")
            else:
                out.append(f"        else if {sel} {base}_q <= wdata{_sl(f)};")
            out.append("    end")
            out.append(f"    assign {base} = {base}_q;")
            out.append("")
    out.append("    always @(*) begin")
    out.append(f"        rdata = {_lit(w, 0)};")
    out.append("        case (addr)")
    for r in model["regs"]:
        parts = []
        for f in r["fields"]:
            base = f"{r['name']}_{f['name']}"
            k = f["kind"]
            if k in ("rw", "w1c"):
                parts.append(f"rdata{_sl(f)} = {base}_q;")
            elif k == "ro":
                parts.append(f"rdata{_sl(f)} = {base};")
            elif k == "const":
                parts.append(f"rdata{_sl(f)} = {_lit(f['width'], f['reset'])};")
        body = " ".join(parts) if parts else f"rdata = {_lit(w, 0)};"
        out.append(f"            ADDR_{r['name'].upper()}: begin {body} end")
    out.append(f"            default: rdata = {_lit(w, 0)};")
    out.append("        endcase")
    out.append("    end")
    unused = []
    if not stored:
        unused = ["clk", "rst", "wr_en", "wdata"]
    else:
        unused = [f"wdata[{i}]" for i in range(w) if i not in used_wdata]
    if unused:
        out.append("")
        out.append("    // bus bits no field takes (verilator's *unused* rule)")
        out.append(f"    wire _unused_ok = &{{1'b0, {', '.join(unused)}, 1'b0}};")
    out.append("")
    out.append("endmodule")
    return "\n".join(out) + "\n"


def reset_view(model: dict, reg: dict) -> int:
    """What a read of reg returns right after reset with every hardware
    input low."""
    v = 0
    for f in reg["fields"]:
        if f["kind"] in ("rw", "w1c", "const"):
            v |= f["reset"] << f["lsb"]
    return v


def unmapped_address(model: dict) -> int | None:
    step = model["width"] // 8
    used = {r["offset"] for r in model["regs"]}
    for a in range(0, 1 << addr_width(model), step):
        if a not in used:
            return a
    return None


_TB_RUNTIME = '''
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

CLK_NS = 10


def _mask(f):
    return ((1 << f["width"]) - 1) << f["lsb"]


def _reset_view(reg):
    v = 0
    for f in reg["fields"]:
        if f["kind"] in ("rw", "w1c", "const"):
            v |= f["reset"] << f["lsb"]
    return v


def _hw(dut, reg, f, suffix=""):
    return getattr(dut, f"{reg['name']}_{f['name']}{suffix}")


async def _start(dut):
    cocotb.start_soon(Clock(dut.clk, CLK_NS, unit="ns").start())
    dut.wr_en.value = 0
    dut.addr.value = 0
    dut.wdata.value = 0
    for reg in MODEL["regs"]:
        for f in reg["fields"]:
            if f["kind"] == "ro":
                _hw(dut, reg, f).value = 0
            elif f["kind"] == "w1c":
                _hw(dut, reg, f, "_set").value = 0
    dut.rst.value = 1
    for _ in range(2):
        await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rst.value = 0


async def _write(dut, addr, data):
    dut.addr.value = addr
    dut.wdata.value = data
    dut.wr_en.value = 1
    await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.wr_en.value = 0


async def _read(dut, addr):
    dut.addr.value = addr
    await Timer(1, unit="ns")
    return int(dut.rdata.value)


async def _expect(dut, reg, want, what):
    got = await _read(dut, reg["offset"])
    assert got == want, (f"{reg['name']} @ {reg['offset']:#x}: read "
                         f"{got:#x}, expected {want:#x} ({what})")


def _expect_outputs(dut, reg, state, what):
    for f in reg["fields"]:
        if f["kind"] in ("rw", "wo", "w1c"):
            got = int(_hw(dut, reg, f).value)
            assert got == state[f["name"]], (
                f"{reg['name']}.{f['name']} output is {got:#x}, expected "
                f"{state[f['name']]:#x} ({what})")


def _view(reg, state):
    v = 0
    for f in reg["fields"]:
        if f["kind"] in ("rw", "w1c", "const"):
            v |= state[f["name"]] << f["lsb"]
    return v


async def check_register(dut, name):
    """Reset value, each field's access behaviour, and that writing this
    register changes no other register (address decode)."""
    reg = next(r for r in MODEL["regs"] if r["name"] == name)
    await _start(dut)
    state = {f["name"]: (f["reset"] if f["kind"] in ("rw", "w1c", "const")
                         else 0) for f in reg["fields"]}
    await _expect(dut, reg, _view(reg, state), "reset value")
    _expect_outputs(dut, reg, state, "after reset")
    full = (1 << MODEL["width"]) - 1
    alt = int("01" * (MODEL["width"] // 2), 2)
    for pat in (full, alt, full ^ alt, 0):
        await _write(dut, reg["offset"], pat)
        for f in reg["fields"]:
            bits = (pat & _mask(f)) >> f["lsb"]
            if f["kind"] in ("rw", "wo"):
                state[f["name"]] = bits
            elif f["kind"] == "w1c":
                state[f["name"]] &= ~bits
        await _expect(dut, reg, _view(reg, state), f"after writing {pat:#x}")
        _expect_outputs(dut, reg, state, f"after writing {pat:#x}")
    for f in reg["fields"]:
        if f["kind"] == "ro":
            ones = (1 << f["width"]) - 1
            for v in (ones, int("01" * f["width"], 2) & ones, 0):
                _hw(dut, reg, f).value = v
                want = _view(reg, state) | (v << f["lsb"])
                await _expect(dut, reg, want, f"{f['name']} input driven "
                              f"to {v:#x}")
        elif f["kind"] == "w1c":
            ones = (1 << f["width"]) - 1
            _hw(dut, reg, f, "_set").value = ones
            await RisingEdge(dut.clk)
            await FallingEdge(dut.clk)
            _hw(dut, reg, f, "_set").value = 0
            state[f["name"]] = ones
            await _expect(dut, reg, _view(reg, state), f"{f['name']} set by "
                          "hardware")
            await _write(dut, reg["offset"], 0)
            await _expect(dut, reg, _view(reg, state), f"{f['name']} after "
                          "writing 0 (must stay set)")
            await _write(dut, reg["offset"], _mask(f))
            state[f["name"]] = 0
            await _expect(dut, reg, _view(reg, state), f"{f['name']} after "
                          "writing 1s (must clear)")
    for other in MODEL["regs"]:
        if other is reg:
            continue
        await _expect(dut, other, _reset_view(other),
                      f"untouched while {reg['name']} @ {reg['offset']:#x} "
                      "was written")
'''


def render_tests(model: dict, rdl_rel: str) -> str:
    validate(model)
    name = model["name"]
    req = auto_req_id(name)
    lines = [f'"""Register tests for {name}, generated from {rdl_rel}.',
             "",
             "One test per register: its reset value, each field's access",
             "behaviour, and that writing it changes no other register. Each",
             f"is tagged with the auto requirement {req}, which the sim gate",
             'requires while spec.yaml has a regmap."""',
             f"MODEL = {json.dumps(model, indent=1, sort_keys=True)}",
             _TB_RUNTIME]
    for r in model["regs"]:
        lines += ["", f"# req: {req}", "@cocotb.test()",
                  f"async def test_reg_{r['name']}(dut):",
                  f'    """{r["name"]} @ {r["offset"]:#x}"""',
                  f"    await check_register(dut, {r['name']!r})", ""]
    gap = unmapped_address(model)
    if gap is not None:
        lines += ["", f"# req: {req}", "@cocotb.test()",
                  "async def test_unmapped_address(dut):",
                  f'    """{gap:#x} holds no register: reads 0 and a write '
                  'there changes nothing"""',
                  "    await _start(dut)",
                  f"    await _write(dut, {gap:#x}, (1 << MODEL['width']) - 1)",
                  f"    got = await _read(dut, {gap:#x})",
                  f"    assert got == 0, f'unmapped {gap:#x} read {{got:#x}}'",
                  "    for reg in MODEL['regs']:",
                  "        await _expect(dut, reg, _reset_view(reg), "
                  f"'after a write to unmapped {gap:#x}')", ""]
    return "\n".join(lines).rstrip() + "\n"


def render_markdown(model: dict, rdl_rel: str) -> str:
    name, w = model["name"], model["width"]
    hexw = w // 4
    out = [f"# {name} register map", "",
           f"Generated from `{rdl_rel}` by `engine/scripts/regmap.py`; do not "
           "edit.", "",
           f"{w}-bit registers on a simple bus (addr, wdata, wr_en, rdata), "
           f"{addr_width(model)}-bit byte address. A read of an unmapped "
           "address returns 0.", "",
           "| Offset | Register | Reset | Field | Bits | Access | Field reset "
           "| Description |",
           "|---|---|---|---|---|---|---|---|"]
    for r in model["regs"]:
        first = True
        for f in sorted(r["fields"], key=lambda f: -f["lsb"]):
            bits = (f"{f['lsb'] + f['width'] - 1}:{f['lsb']}"
                    if f["width"] > 1 else str(f["lsb"]))
            fr = f"{f['reset']:#x}" if f["kind"] in ("rw", "w1c",
                                                     "const") else "-"
            desc = (f["desc"] or "").replace("|", "\\|").replace("\n", " ")
            if first:
                lead = (f"| {r['offset']:#06x} | {r['name']} | "
                        f"0x{reset_view(model, r):0{hexw}x} ")
            else:
                lead = "| | | "
            out.append(f"{lead}| {f['name']} | {bits} | {f['kind']} | {fr} "
                       f"| {desc} |")
            first = False
    out.append("")
    out.append("Access: rw read/write; wo write-only (reads 0); ro read-only, "
               "driven by hardware; const read-only constant; w1c set by "
               "hardware (`<reg>_<field>_set`), cleared by writing 1.")
    return "\n".join(out) + "\n"


# ------------------------------------------------------------- hash header
def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def with_header(body: str, rdl_rel: str, rdl_text: str, comment: str) -> str:
    head = [f"{comment} {HEADER_TAG} generated from {rdl_rel} by "
            "engine/scripts/regmap.py; do not edit.",
            f"{comment} Change the .rdl and run regmap.py again: a hand edit "
            "fails the hash check.",
            f"{comment} rdl-sha256: {_sha(rdl_text)}",
            f"{comment} body-sha256: {_sha(body)}"]
    return "\n".join(head) + "\n" + body


_HASH_RE = re.compile(r"^(?://|#) (rdl|body)-sha256: ([0-9a-f]{64})$")


def read_header(text: str) -> tuple[dict, str] | None:
    """({'rdl': sha, 'body': sha}, body) for a file with_header() wrote,
    else None."""
    lines = text.split("\n")
    if len(lines) < 5 or HEADER_TAG not in lines[0]:
        return None
    hashes = {}
    for ln in lines[2:4]:
        m = _HASH_RE.match(ln)
        if not m:
            return None
        hashes[m.group(1)] = m.group(2)
    if set(hashes) != {"rdl", "body"}:
        return None
    return hashes, "\n".join(lines[4:])


def check_generated(ws: Path, spec: dict, which: str, gate: str) -> list[dict]:
    """Findings for the generated `which` file ('rtl' or 'tb') of the
    spec's regmap: missing, hand edited, or stale against the .rdl."""
    from checklib import violation
    rel = spec_regmap(spec)
    if rel is None:
        return []
    out: list[dict] = []
    rdl = ws / rel
    if not rdl.is_file():
        return [violation(gate, "error", "spec/spec.yaml", None,
                          "regmap_missing_rdl", [],
                          f"spec.yaml regmap names {rel}, which does not "
                          "exist", "regmaplib")]
    rdl_text = rdl.read_text(encoding="utf-8")
    found = sorted(ws.glob("rtl/*.v" if which == "rtl"
                           else f"{TB_SUBDIR}/test_*.py"))
    mine = []
    for p in found:
        txt = p.read_text(encoding="utf-8", errors="replace")
        hdr = read_header(txt)
        if txt.split("\n", 1)[0].find(HEADER_TAG) >= 0 and \
                f"generated from {rel} " in txt.split("\n", 1)[0]:
            mine.append((p, txt, hdr))
    if not mine:
        return [violation(gate, "error", rel, None, "regmap_not_generated",
                          [], f"spec.yaml has regmap {rel} but no generated "
                          f"{'register block under rtl/' if which == 'rtl' else 'tests under ' + TB_SUBDIR + '/'}"
                          ": run `eda python engine/scripts/regmap.py "
                          "--workspace <ws>`", "regmaplib")]
    for p, txt, hdr in mine:
        frel = str(p.relative_to(ws))
        if hdr is None:
            out.append(violation(gate, "error", frel, None,
                                 "regmap_hand_edited", [],
                                 f"{frel}'s regmap header was edited (its "
                                 "hash lines are gone): run regmap.py again "
                                 "and make the change in "
                                 f"{rel}", "regmaplib"))
            continue
        hashes, body = hdr
        if _sha(body) != hashes["body"]:
            out.append(violation(gate, "error", frel, None,
                                 "regmap_hand_edited", [],
                                 f"{frel} was edited by hand since regmap.py "
                                 f"wrote it from {rel} (its body no longer "
                                 "matches its hash): make the change in the "
                                 ".rdl and run regmap.py again", "regmaplib"))
        elif _sha(rdl_text) != hashes["rdl"]:
            out.append(violation(gate, "error", frel, None, "regmap_stale",
                                 [], f"{rel} changed since {frel} was "
                                 "generated from it: run regmap.py again",
                                 "regmaplib"))
    return out


def regmap_tb_module(ws: Path, spec: dict) -> tuple[str, str] | None:
    """(test module stem, register block module) of the generated tests,
    or None when the spec has no regmap or they are not there."""
    rel = spec_regmap(spec)
    if rel is None:
        return None
    for p in sorted((ws / TB_SUBDIR).glob("test_*.py")):
        first = p.read_text(encoding="utf-8", errors="replace").split("\n",
                                                                       1)[0]
        if HEADER_TAG in first and f"generated from {rel} " in first:
            return p.stem, p.stem[len("test_"):]
    return None
