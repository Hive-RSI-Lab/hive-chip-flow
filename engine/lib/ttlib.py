"""ttlib.py - the Tiny Tapeout GF180 template: pin budget, wrapper
generation and the merged LibreLane config (docs/design.md 1.5/"### M4.").

New at M4 - nothing to port. `engine/reference/tt/` vendors the pieces
(VENDORED.md has the commits + licences); this module is the only code that
reads them. Two rules the design states directly:

  "Tile size and pin constraints come from the template, never typed by
  hand" (M4 boundaries) - `pin_budget()` gets the ui_in/uo_out/uio_*
  bus widths by PARSING the vendored `tt_block_1x1_pgvdd.def`'s own PINS
  section, and `tile_die_area()` reads the vendored `tile_sizes.yaml`;
  neither is a literal `8` or a `DIE_AREA` string typed anywhere in this
  file. `gf180_tech()` imports the vendored `tech.py` module directly and
  returns its `tech_map["gf180mcuD"]` object, so the PDK-specific LibreLane
  keys (LIB_SYNTH, STA_CORNERS, ...) come from that file too.

  "a script generates tt_um_<name>.v from tt_pins" (M4 boundaries) -
  `generate_tt_wrapper()`.

tt_pins schema (spec.yaml, docs/design.md 1.4's `tt_pins: {name: pin}`):
    tt_pins:
      <port-name>: "<expr>"
where <port-name> is a key of spec.yaml's `ports` map (or the two synthetic
ports every digital block has for free: the clock net and, when the design
declares a `rst` port, nothing special - the reset polarity is spelled out
in the expr itself) and <expr> is one of:
    clk | ena | rst_n | ~rst_n
    ui_in[<n>] | ui_in[<hi>:<lo>] | uio_in[<n>] | uio_in[<hi>:<lo>]
    uo_out[<n>] | uo_out[<hi>:<lo>] | uio_out[<n>] | uio_out[<hi>:<lo>]
    uio_oe[<n>] | uio_oe[<hi>:<lo>]
An input-direction port may use a leading `~` (the only transform this
generator supports - a reset polarity flip, the one real case in the
corpus); an output-direction port may not (you cannot inject a NOT gate
into an output net through a bare port connection the way you can invert a
bare input wire, and no corpus design has needed it). A `uio_oe` bit no
port drives is constant: high where a port drives that `uio_out` bit, low
otherwise. A port mapped to `uio_oe` drives those enables itself, which
is how a design turns a uio pin around at run time (a tri-state bus: the
same bits mapped to `uio_in` and `uio_out` too); each `uio_oe` bit it
drives needs its `uio_out` bit driven by a port as well.

macros (M10, docs/design.md "### M10.": "the digital side hardens with the
analog GDS as a LibreLane macro") - an optional spec.yaml list, written by
check_top_harden.py for an msde block's assembled top, never by hand:
    macros:
      - cell: <macro cell name>        instance: <instance name>
        location: [x_um, y_um]         orientation: N
        power: {vdd: <macro pin>, vss: <macro pin>}
        pins: {<macro pin>: <port>}    # port = a key of spec.yaml `ports`
        files: {gds: .., lef: .., vh: .., spice: ..,   # absolute paths
                lib_<pvt>: ..}                         # optional, per corner
A port a macro pin binds is wired to that macro inside the wrapper, so it
takes NO tt_pins entry (and may not have one). Power pins go to VPWR/VGND
through PDN_MACRO_CONNECTIONS, never through the wrapper.

Analog tile (tt-analog-tile): a macro entry may also carry
        ua: {<macro pin>: <k>}          # the pin goes out on analog pad ua[k]
and the spec may carry `tiles:`. A spec with any `ua` pin is an ANALOG tile:
its pin template is the vendored `def/analog/tt_analog_<tiles>.def` (the
digital pins plus ua[7:0] on Metal4), `tiles` defaults to the vendored
ttgf-analog-template's own `tiles` value, the wrapper gains the template's
`inout wire [7:0] ua` port with each pin wired straight to ua[k], the
resizer never touches a ua[k] net (RSZ_DONT_TOUCH_RX), and
info.yaml carries `analog_pins` and the ua pinout that precheck.py's
analog pin check reads. The ua indices must be 0..n-1 with n no more than
the template allows: precheck fails any ua[k] below analog_pins that has
no metal on it.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

TT_DIR = Path(__file__).resolve().parents[1] / "reference" / "tt"
TEMPLATE_DIR = TT_DIR / "ttgf-verilog-template"
ANALOG_TEMPLATE_INFO_YAML = TT_DIR / "ttgf-analog-template" / "info.yaml"
SUPPORT_DIR = TT_DIR / "tt-support-tools"
PRECHECK_DIR = SUPPORT_DIR / "precheck"
TEMPLATE_CONFIG = TEMPLATE_DIR / "src" / "config.json"
TEMPLATE_INFO_YAML = TEMPLATE_DIR / "info.yaml"
TECH_PY = SUPPORT_DIR / "tech.py"
TILE_SIZES_YAML = SUPPORT_DIR / "tech" / "gf180mcuD" / "tile_sizes.yaml"
DEF_DIR = SUPPORT_DIR / "tech" / "gf180mcuD" / "def"
ANALOG_DEF_DIR = DEF_DIR / "analog"

PDK_NAME = "gf180mcuD"
DEFAULT_TILES = "1x1"

# name -> (is_input, needs a matching uio_oe bit forced high)
_BUS_KIND = {
    "ui_in": ("in", None),
    "uio_in": ("in", None),
    "uo_out": ("out", None),
    "uio_out": ("out", "uio_oe"),
    "uio_oe": ("out", None),
}
# every bus the DEF template places pins for
_ALL_BUSES = tuple(_BUS_KIND)
_SCALAR_IN = {"clk", "ena", "rst_n"}

PIN_EXPR_RE = re.compile(
    r"\A(?P<inv>~)?(?P<base>clk|ena|rst_n|ui_in|uo_out|uio_in|uio_out|uio_oe)"
    r"(?:\[(?P<hi>\d+)(?::(?P<lo>\d+))?\])?\Z")


class TTError(RuntimeError):
    """A tt_pins mapping, or the vendored template itself, is unusable."""


def def_template_path(tiles: str = DEFAULT_TILES,
                      analog: bool = False) -> Path:
    if analog:
        return ANALOG_DEF_DIR / f"tt_analog_{tiles}.def"
    return DEF_DIR / f"tt_block_{tiles}_pgvdd.def"


def pin_budget(tiles: str = DEFAULT_TILES,
               analog: bool = False) -> dict[str, int]:
    """{'ui_in': 8, 'uo_out': 8, 'uio_in': 8, 'uio_out': 8} - the bus widths
    the vendored DEF template's own PINS section declares (its highest
    `<bus>[N]` index + 1 each), never a hardcoded 8; an analog template
    adds 'ua'. Raises TTError if the template is missing or declares no
    bits for a bus this module wires."""
    path = def_template_path(tiles, analog)
    if not path.is_file():
        raise TTError(f"no vendored DEF template at {path} (tiles={tiles!r})")
    text = path.read_text(encoding="utf-8")
    widths: dict[str, int] = {}
    for bus in (*_ALL_BUSES, "ua") if analog else _ALL_BUSES:
        idxs = [int(m.group(1)) for m in
                re.finditer(rf"-\s+{bus}\[(\d+)\]\s+\+\s+NET", text)]
        if not idxs:
            raise TTError(f"{path}: no {bus}[N] pins found")
        widths[bus] = max(idxs) + 1
    return widths


def tile_die_area(tiles: str = DEFAULT_TILES) -> str:
    if not TILE_SIZES_YAML.is_file():
        raise TTError(f"no vendored tile_sizes.yaml at {TILE_SIZES_YAML}")
    import yamlio
    data = yamlio.safe_load(TILE_SIZES_YAML.read_text(encoding="utf-8"))
    if tiles not in data:
        raise TTError(f"{TILE_SIZES_YAML}: no entry for tiles={tiles!r} "
                      f"(known: {sorted(data)})")
    return data[tiles]


def _analog_template_field(pattern: str, what: str) -> str:
    if not ANALOG_TEMPLATE_INFO_YAML.is_file():
        raise TTError(f"no vendored analog template at "
                      f"{ANALOG_TEMPLATE_INFO_YAML}")
    m = re.search(pattern, ANALOG_TEMPLATE_INFO_YAML.read_text(
        encoding="utf-8"), re.MULTILINE)
    if not m:
        raise TTError(f"{ANALOG_TEMPLATE_INFO_YAML}: no {what}")
    return m.group(1)


def analog_default_tiles() -> str:
    """The analog template's own `tiles` value (its smallest tile)."""
    return _analog_template_field(r'^\s*tiles:\s*"([^"]+)"', "tiles")


def analog_pin_limit() -> int:
    """How many ua pins a project may use, from the analog template's
    `analog_pins: ... # Valid values: 0 to <n>` line."""
    return int(_analog_template_field(
        r"^\s*analog_pins:.*#\s*Valid values:\s*0 to (\d+)",
        "analog_pins limit"))


def ua_pins(spec: dict) -> dict[str, int]:
    """{macro pin: k} for every macro pin the spec sends to ua[k]."""
    out: dict[str, int] = {}
    for m in spec.get("macros") or []:
        out.update(m.get("ua") or {})
    return out


def ua_pads(spec: dict) -> dict[int, str]:
    """{k: macro pin} for every ua[k] the spec uses. Count pads here, not
    in ua_pins: two macros may name their pins alike."""
    return {k: pin for m in spec.get("macros") or []
            for pin, k in (m.get("ua") or {}).items()}


def is_analog(spec: dict) -> bool:
    return bool(ua_pins(spec))


def spec_tiles(spec: dict) -> str:
    """The spec's `tiles`, else the digital (1x1) or analog template's
    default."""
    return spec.get("tiles") or (analog_default_tiles() if is_analog(spec)
                                 else DEFAULT_TILES)


def validate_ua_pins(spec: dict, tiles: str) -> list[str]:
    """Problems with the macros' `ua` maps: each k an integer, used once,
    the set exactly 0..n-1 (precheck.py fails an unwired ua[k] below
    analog_pins) and n within the template's limit."""
    problems: list[str] = []
    seen: dict[int, str] = {}
    for m in spec.get("macros") or []:
        for pin, k in (m.get("ua") or {}).items():
            if pin in (m.get("pins") or {}):
                problems.append(f"macro pin {pin!r} is bound to a port and "
                                "may not also go to a ua pad")
            if not isinstance(k, int) or isinstance(k, bool) or k < 0:
                problems.append(f"macro pin {pin!r}: ua index {k!r} is not "
                                "a non-negative integer")
                continue
            if k in seen:
                problems.append(f"ua[{k}] is claimed by both {seen[k]!r} "
                                f"and {pin!r}")
            seen[k] = pin
    if not seen:
        return problems
    limit = min(analog_pin_limit(), pin_budget(tiles, True)["ua"])
    n = len(seen)
    if n > limit:
        problems.append(f"{n} ua pins used, the analog tile allows {limit}")
    gaps = sorted(set(range(n)) - set(seen))
    if gaps:
        problems.append(f"ua pins must be ua[0] to ua[{n - 1}] with no gap "
                        f"(precheck fails an unwired pad below analog_pins); "
                        f"missing {['ua[%d]' % g for g in gaps]}")
    return problems


def load_template_config() -> dict:
    """The vendored `src/config.json`, comments stripped the same way
    tt-support-tools' own config_utils.read_json_config does (a literal
    `"//"` key, last-one-wins under json.loads - never a value this code
    tries to interpret)."""
    if not TEMPLATE_CONFIG.is_file():
        raise TTError(f"no vendored template config at {TEMPLATE_CONFIG}")
    data = json.loads(TEMPLATE_CONFIG.read_text(encoding="utf-8"))
    data.pop("//", None)
    return data


_TECH_MODULE = None


def gf180_tech():
    """`tech_map["gf180mcuD"]` from the vendored `tech.py`, imported by
    file path (never installed as a package - it is vendored, not a
    dependency) and cached for the process."""
    global _TECH_MODULE
    if _TECH_MODULE is None:
        if not TECH_PY.is_file():
            raise TTError(f"no vendored tech.py at {TECH_PY}")
        spec = importlib.util.spec_from_file_location("chip_flow_vendored_tt_tech",
                                                       TECH_PY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _TECH_MODULE = mod
    return _TECH_MODULE.tech_map[PDK_NAME]


def _precheck_module(name: str):
    """A module of the vendored TT precheck (tech_data, klayout_tools),
    imported by file path under a private name, like gf180_tech()."""
    path = PRECHECK_DIR / f"{name}.py"
    if not path.is_file():
        raise TTError(f"no vendored precheck module at {path}")
    spec = importlib.util.spec_from_file_location(
        f"chip_flow_vendored_tt_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def gds_layer_problems(gds_path, pdk_root) -> list[str]:
    """The TT precheck's two layer checks on one GDS, as reasons (empty:
    the GDS may go in a TT tile). Mirrors precheck.py: a (layer, datatype)
    with a shape or text that tech_data's valid_layers does not list is
    an invalid layer, and a layer tech_data forbids (Metal5 and its label
    on gf180mcuD, the tile's own power grid) is refused if present at all.
    Reads the GDS with klayout.db, since gdstk is not in the image."""
    import klayout.db as kdb

    tech = _precheck_module("tech_data")
    tools = _precheck_module("klayout_tools")
    lyp = (Path(pdk_root) / "libs.tech" / "klayout" / "tech" /
           tech.lyp_filename[PDK_NAME])
    every = tools.parse_lyp_layers(str(lyp), only_valid=False)
    shown = tools.parse_lyp_layers(str(lyp), only_valid=True)
    valid = {(every[n].layer, every[n].data_type) if isinstance(n, str)
             else tuple(n) for n in tech.valid_layers[PDK_NAME]}
    layout = kdb.Layout()
    layout.read(str(gds_path))
    used = set()
    for li in layout.layer_indexes():
        if any(not c.shapes(li).is_empty() for c in layout.each_cell()):
            info = layout.get_info(li)
            used.add((info.layer, info.datatype))
    problems = [f"layer {l}/{d} is not a valid TT layer"
                for l, d in sorted(used - valid)]
    for name in tech.forbidden_layers[PDK_NAME]:
        info = shown[name]
        if (info.layer, info.data_type) in used:
            problems.append(f"{name} ({info.layer}/{info.data_type}) is "
                            "forbidden in a TT tile")
    return problems


def parse_pin_expr(expr: str) -> dict:
    """{'invert': bool, 'base': 'ui_in'|'clk'|..., 'hi': int|None,
    'lo': int|None}. Raises TTError on anything not matching the grammar
    this docstring's module-level comment spells out."""
    if not isinstance(expr, str):
        raise TTError(f"tt_pins expression must be a string, got {expr!r}")
    m = PIN_EXPR_RE.match(expr.strip())
    if not m:
        raise TTError(f"tt_pins expression {expr!r} does not match the "
                      "grammar (clk|ena|rst_n|ui_in[..]|uo_out[..]|"
                      "uio_in[..]|uio_out[..]|uio_oe[..], optionally "
                      "~-prefixed)")
    base = m.group("base")
    invert = bool(m.group("inv"))
    if base in _SCALAR_IN and m.group("hi") is not None:
        raise TTError(f"tt_pins expression {expr!r}: {base!r} takes no bit index")
    if base not in _SCALAR_IN and m.group("hi") is None:
        raise TTError(f"tt_pins expression {expr!r}: {base!r} needs a bit "
                      "index or range")
    hi = int(m.group("hi")) if m.group("hi") is not None else None
    lo = int(m.group("lo")) if m.group("lo") is not None else hi
    if hi is not None and lo is not None and lo > hi:
        raise TTError(f"tt_pins expression {expr!r}: lo > hi")
    return {"invert": invert, "base": base, "hi": hi, "lo": lo}


def macro_bound_ports(spec: dict) -> dict[str, tuple[str, str]]:
    """{port: (instance, macro pin)} for every spec port a `macros` entry
    binds (module docstring); empty for a spec with no macros."""
    bound: dict[str, tuple[str, str]] = {}
    for m in spec.get("macros") or []:
        for pin, port in (m.get("pins") or {}).items():
            bound[port] = (m["instance"], pin)
    return bound


def validate_tt_pins(spec: dict, tiles: str | None = None) -> list[str]:
    """Plain-English problem strings (empty = clean) - "tt_pins fit the
    tile" (gates.yaml's spec_lint description): every spec.yaml port is
    mapped, every mapping matches the port's own direction and width, an
    input mapping may invert and an output mapping may not, and no two
    ports claim the same physical bit."""
    problems: list[str] = []
    ports = spec.get("ports") or {}
    tt_pins = spec.get("tt_pins") or {}
    if not tt_pins:
        return ["spec.yaml has no non-empty 'tt_pins' mapping"]
    tiles = tiles or spec_tiles(spec)
    try:
        budget = pin_budget(tiles, is_analog(spec))
    except TTError as exc:
        return [str(exc)]
    problems += validate_ua_pins(spec, tiles)
    claimed: dict[str, set[int]] = {bus: set() for bus in _BUS_KIND}
    bound = macro_bound_ports(spec)
    for port in sorted(set(bound) - set(ports)):
        problems.append(f"a macro pin binds {port!r}, which is not in "
                        "spec.yaml 'ports'")
    for name, port in ports.items():
        if name in bound:
            # a digital OUTPUT that feeds a macro pin may also fan out to a
            # TT output pad (debug visibility); an input may not
            if name in tt_pins and port.get("dir") != "output":
                problems.append(f"port {name!r} is wired to macro pin "
                                f"{'.'.join(bound[name])} and may not also "
                                "have a tt_pins mapping")
            if name not in tt_pins:
                continue
        if name not in tt_pins:
            problems.append(f"port {name!r} has no tt_pins mapping")
            continue
        try:
            parsed = parse_pin_expr(tt_pins[name])
        except TTError as exc:
            problems.append(str(exc))
            continue
        width = int(port.get("width", 1))
        pin_width = (1 if parsed["hi"] is None
                    else parsed["hi"] - parsed["lo"] + 1)
        if pin_width != width:
            problems.append(f"port {name!r} is {width} bit(s) wide but "
                            f"tt_pins maps it to {pin_width} bit(s) "
                            f"({tt_pins[name]!r})")
        base = parsed["base"]
        direction = port.get("dir")
        if base in _SCALAR_IN:
            if direction != "input":
                problems.append(f"port {name!r} is {direction!r} but maps "
                                f"to {base!r}, an input-only TT pin")
            continue
        kind, _ = _BUS_KIND[base]
        if kind == "in" and direction != "input":
            problems.append(f"port {name!r} is {direction!r} but maps to "
                            f"{base}, an input bus")
        if kind == "out":
            if direction != "output":
                problems.append(f"port {name!r} is {direction!r} but maps "
                                f"to {base}, an output bus")
            if parsed["invert"]:
                problems.append(f"port {name!r}: an output mapping "
                                "('{}') cannot be inverted".format(
                                    tt_pins[name]))
        n_bits = budget.get(base, 0)
        hi = parsed["hi"] if parsed["hi"] is not None else 0
        lo = parsed["lo"] if parsed["lo"] is not None else 0
        if hi >= n_bits or lo < 0:
            problems.append(f"port {name!r} maps to {base}[{hi}:{lo}] but "
                            f"the tile only has {base}[{n_bits - 1}:0]")
            continue
        overlap = claimed[base] & set(range(lo, hi + 1))
        if overlap:
            problems.append(f"port {name!r} claims {base}{sorted(overlap)} "
                            "already used by another port")
        claimed[base].update(range(lo, hi + 1))
    both = sorted((claimed["uio_in"] & claimed["uio_out"])
                  - claimed["uio_oe"])
    if both:
        # the wrapper ties these uio_oe bits high, so the pin never turns
        # around and the input only reads back the design's own output
        problems.append(
            "uio_oe_constant_bidir: uio"
            f"{both} is mapped to both uio_in and uio_out but no port "
            f"drives uio_oe{both}; map an output-enable port to uio_oe")
    for b in sorted(claimed["uio_oe"] - claimed["uio_out"]):
        problems.append(f"uio_oe[{b}] is driven by a port but no port "
                        f"drives uio_out[{b}]: the pin would only ever "
                        "output 0")
    extra = set(tt_pins) - set(ports)
    if extra:
        problems.append(f"tt_pins names ports not in spec.yaml 'ports': "
                        f"{sorted(extra)}")
    return problems


def is_wrapper_input(port: str) -> bool:
    """Whether `port` (`ena`, `ui_in[4]`) is an input of the TT wrapper."""
    base = port.split("[", 1)[0]
    return base in _SCALAR_IN or _BUS_KIND.get(base, ("",))[0] == "in"


def wrapper_name(spec: dict) -> str:
    top = spec.get("top") or ""
    return top if top.startswith("tt_um_") else f"tt_um_{top}"


# The tile's pad reset. TT's rst_n pin is driven from off chip, with no
# timing relation to clk, so the generated wrapper passes it through a
# reset synchroniser of PAD_RESET_LATENCY flops on clk before it reaches
# the block: rst_n low clears every flop at once, so the assertion reaches
# the block with no clock edge, and the release reaches it that many clock
# edges after the pad rises. This is the one place the latency is
# stated. The wrapper's flops, the RTL sim frame (write_sim_frame) and the
# glsim harness all take it from here, and the harness and the frame
# publish it on PAD_RESET_LATENCY_NET, which tb/ and holdout/ read through
# engine/lib/padreset.py, so one bench sees the same latency in RTL sim and
# in glsim.
PAD_RESET_LATENCY = 2
PAD_RESET_SYNC_FLOP = "rst_n_sync_q"
PAD_RESET_LATENCY_NET = "tt_pad_reset_latency"


# A tile can opt out of the synchroniser, but only in the open: spec.yaml
#   pad_reset_sync: {mode: off, reason: "<why, and the issue that drops it>"}
# The wrapper then passes rst_n straight to the block (latency 0). harden
# and precheck record it in their facts and release prints it as the
# named warning PAD_RESET_SYNC_OFF; the cdc gate still checks that tile's
# rst_n as an async input. A mode other than off, or no reason, refuses.
PAD_RESET_SYNC_KEY = "pad_reset_sync"
PAD_RESET_SYNC_OFF = "pad_reset_sync_off"


class PadResetOptOutError(TTError):
    """spec.yaml's pad_reset_sync is malformed or has no reason."""


def pad_reset_opt_out(spec: dict) -> str | None:
    """The reason the tile opts out of the pad reset synchroniser, or None
    when it keeps it (no pad_reset_sync key). Raises PadResetOptOutError
    on a malformed key or a missing or empty reason."""
    cfg = spec.get(PAD_RESET_SYNC_KEY)
    if cfg is None:
        return None
    if not isinstance(cfg, dict) or set(cfg) - {"mode", "reason"}:
        raise PadResetOptOutError(
            "pad_reset_sync_malformed: spec.yaml 'pad_reset_sync' takes "
            "{mode: off, reason: <string>} and nothing else")
    # YAML 1.1 reads a bare `off` as False
    if cfg.get("mode") not in (False, "off"):
        raise PadResetOptOutError(
            "pad_reset_sync_malformed: 'pad_reset_sync.mode' must be off "
            "(leave the key out to keep the synchroniser)")
    reason = cfg.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise PadResetOptOutError(
            "pad_reset_sync_no_reason: 'pad_reset_sync: {mode: off}' needs "
            "a non-empty 'reason' saying why the tile skips the rst_n "
            "synchroniser and what would let it drop the opt-out")
    return reason.strip()


def pad_reset_facts(spec: dict) -> dict:
    """What harden and precheck record about the tile's pad reset: the
    latency the wrapper puts on rst_n and, when opted out, the reason."""
    reason = pad_reset_opt_out(spec)
    return {"latency": pad_reset_latency(spec), "sync": reason is None,
            "opt_out_reason": reason}


def pad_reset_latency(spec: dict) -> int:
    """Clock edges the generated wrapper puts between the rst_n pad and the
    block: PAD_RESET_LATENCY when a block input maps to rst_n and the
    block's primary clock enters on the tile's clk pin (the synchroniser's
    clock), else 0 (no synchroniser: nothing reads the pad, no clk to
    sample it on, or the tile opts out through pad_reset_sync). Raises
    PadResetOptOutError on a malformed opt-out."""
    if pad_reset_opt_out(spec) is not None:
        return 0
    tt_pins = spec.get("tt_pins") or {}
    bound = macro_bound_ports(spec)
    reads_pad = False
    for name, port in (spec.get("ports") or {}).items():
        if port.get("dir") != "input" or name in bound or name not in tt_pins:
            continue
        try:
            if parse_pin_expr(tt_pins[name])["base"] == "rst_n":
                reads_pad = True
        except TTError:
            return 0
    if not reads_pad:
        return 0
    try:
        return PAD_RESET_LATENCY if clock_port(spec) == "clk" else 0
    except TTError:
        return 0


def _pad_reset_sync(n: int) -> list[str]:
    """The wrapper's rst_n synchroniser: n named flops on clk, so a report
    (cdc, synth) shows them as `rst_n_sync_q1`..`rst_n_sync_q<n>`."""
    flops = [f"{PAD_RESET_SYNC_FLOP}{i}" for i in range(1, n + 1)]
    lines = [f"  // pad reset synchroniser: {n} flops on clk "
             "(ttlib.PAD_RESET_LATENCY),",
             "  // cleared at once by rst_n low, released through the chain",
             *(f"  reg {f};" for f in flops),
             "  always @(posedge clk or negedge rst_n) begin",
             "    if (!rst_n) begin",
             *(f"      {f} <= 1'b0;" for f in flops),
             "    end else begin",
             f"      {flops[0]} <= 1'b1;"]
    lines += [f"      {b} <= {a};" for a, b in zip(flops, flops[1:])]
    lines += ["    end", "  end"]
    return lines


def generate_tt_wrapper(spec: dict, tiles: str | None = None,
                        power: bool = False) -> str:
    """The Verilog source of `tt_um_<top>.v`: the fixed TT interface,
    instantiating spec['top'] with every port wired per tt_pins. Raises
    TTError (never emits invalid Verilog) when validate_tt_pins() would
    report a problem. A block input mapped to rst_n is fed through the pad
    reset synchroniser (pad_reset_latency()), not straight from the pin.

    power=True is the analog project's shipped `src/project.v`
    (generate_tt_project): the TT analog template's `VGND`/`VDPWR` ports,
    and each macro's spec `power` pins tied to them under USE_POWER_PINS,
    where its blackbox declares them. The hardened wrapper is power=False:
    LibreLane gives the tile its own VPWR/VGND."""
    problems = validate_tt_pins(spec, tiles)
    if problems:
        raise TTError("tt_pins does not fit the tile: " + "; ".join(problems))
    top = spec["top"]
    wname = wrapper_name(spec)
    ports = spec.get("ports") or {}
    tt_pins = spec["tt_pins"]

    conns: list[str] = []
    in_assigns: list[str] = []
    out_bits: dict[str, dict[int, str]] = {"uo_out": {}, "uio_out": {},
                                           "uio_oe": {}}
    used_ui_bits: set[int] = set()
    used_uio_in_bits: set[int] = set()
    bound = macro_bound_ports(spec)
    sync_n = pad_reset_latency(spec)
    opt_out = pad_reset_opt_out(spec)

    for name, port in sorted(ports.items()):
        width = int(port.get("width", 1))
        wire = f"w_{name}"
        conns.append(f"      .{name}({wire})")
        if name in bound and not (port.get("dir") == "output"
                                  and name in tt_pins):
            # driven by (or driving) a macro pin, not a TT pin
            in_assigns.append(f"  wire [{width - 1}:0] {wire};" if width > 1
                              else f"  wire {wire};")
            continue
        parsed = parse_pin_expr(tt_pins[name])
        if port.get("dir") == "input":
            src = parsed["base"]
            if src == "rst_n" and sync_n:
                expr = f"{PAD_RESET_SYNC_FLOP}{sync_n}"
            elif src in _SCALAR_IN:
                expr = src
            else:
                idx = (f"[{parsed['hi']}:{parsed['lo']}]"
                      if parsed["hi"] != parsed["lo"] else f"[{parsed['hi']}]")
                expr = f"{src}{idx}"
                bits = range(parsed["lo"], parsed["hi"] + 1)
                (used_ui_bits if src == "ui_in" else used_uio_in_bits).update(bits)
            if parsed["invert"]:
                expr = f"~{expr}"
            in_assigns.append(f"  wire [{width - 1}:0] {wire};\n"
                              f"  assign {wire} = {expr};" if width > 1 else
                              f"  wire {wire};\n  assign {wire} = {expr};")
        else:
            in_assigns.append(f"  wire [{width - 1}:0] {wire};" if width > 1
                              else f"  wire {wire};")
            bus = parsed["base"]
            lo = parsed["lo"]
            for bit in range(width):
                bit_expr = wire if width == 1 else f"{wire}[{bit}]"
                out_bits[bus][lo + bit] = bit_expr

    def bus_expr(bus: str, n_bits: int) -> str:
        pieces = [out_bits[bus].get(b, "1'b0") for b in reversed(range(n_bits))]
        return "{" + ", ".join(pieces) + "}"

    tiles = tiles or spec_tiles(spec)
    budget = pin_budget(tiles, is_analog(spec))
    unused_ui = [f"ui_in[{b}]" for b in range(budget["ui_in"])
                if b not in used_ui_bits]
    unused_uio_in = [f"uio_in[{b}]" for b in range(budget["uio_in"])
                    if b not in used_uio_in_bits]
    unused = ["ena", *unused_ui, *unused_uio_in]
    # uio_oe: a port's where tt_pins maps one there; else high for every
    # uio_out bit a port actually drives (TT: 0 = input, 1 = output on that
    # pin) - low, otherwise every uio_out[n] this module writes would be
    # silently ignored downstream (the pin stays configured as an input no
    # matter what this module drives it to).
    if out_bits["uio_oe"]:
        for b in out_bits["uio_out"]:
            out_bits["uio_oe"].setdefault(b, "1'b1")
        uio_oe_expr = bus_expr("uio_oe", budget["uio_oe"])
    else:
        uio_oe_expr = f"{budget['uio_oe']}'b" + "".join(
            "1" if b in out_bits["uio_out"] else "0"
            for b in reversed(range(budget["uio_oe"])))

    lines = [
        "/* generated by engine/lib/ttlib.py::generate_tt_wrapper - do not "
        "hand-edit; regenerate from spec.yaml's tt_pins instead. */",
        "`default_nettype none",
        "",
        f"module {wname} (",
        *(["    input  wire       VGND,",
           "    input  wire       VDPWR,"] if power else []),
        "    input  wire [7:0] ui_in,",
        "    output wire [7:0] uo_out,",
        "    input  wire [7:0] uio_in,",
        "    output wire [7:0] uio_out,",
        "    output wire [7:0] uio_oe,",
        *([f"    inout  wire [{budget['ua'] - 1}:0] ua,"]
          if is_analog(spec) else []),
        "    input  wire       ena,",
        "    input  wire       clk,",
        "    input  wire       rst_n",
        ");",
        *(_pad_reset_sync(sync_n) if sync_n else []),
        *([f"  // pad reset synchroniser off (spec.yaml pad_reset_sync): "
           f"{' '.join(opt_out.split())}"] if opt_out else []),
        *in_assigns,
        "",
        f"  {top} u_{top} (",
        *([",\n".join(conns)] if conns else []),
        "  );",
        "",
        *[line for m in spec.get("macros") or [] for line in (
            f"  {m['cell']} {m['instance']} (",
            *(_macro_power(m) if power else []),
            ",\n".join([*(f"      .{pin}(w_{port})"
                         for pin, port in sorted(m["pins"].items())),
                       *(f"      .{pin}(ua[{k}])"
                         for pin, k in sorted((m.get("ua") or {}).items()))]),
            "  );",
            "")],
        f"  assign uo_out = {bus_expr('uo_out', budget['uo_out'])};",
        f"  assign uio_out = {bus_expr('uio_out', budget['uio_out'])};",
        f"  assign uio_oe = {uio_oe_expr};",
        f"  wire _unused = &{{{', '.join(unused)}, 1'b0}};",
        "endmodule",
        # see generate_glsim_harness's matching comment: `default_nettype
        # none is a standing directive across every file one Icarus run
        # compiles, not scoped to this one - reset it before this file is
        # ever compiled alongside PDK verilog that relies on implicit nets.
        "`default_nettype wire",
        "",
    ]
    return "\n".join(lines)


def _macro_power(macro: dict) -> list[str]:
    """A macro's power pins on the template's rails, under USE_POWER_PINS
    as its blackbox declares them; a macro with no spec `power` gets none."""
    pw = macro.get("power") or {}
    if not (pw.get("vdd") and pw.get("vss")):
        return []
    return ["`ifdef USE_POWER_PINS",
            f"      .{pw['vdd']}(VDPWR),",
            f"      .{pw['vss']}(VGND),",
            "`endif"]


def generate_tt_project(spec: dict, tiles: str | None = None) -> str:
    """The analog project's `src/project.v`: generate_tt_wrapper with the
    template's power ports and the macros' power ties (power=True). Same
    logic as the hardened wrapper, which differs only in those lines."""
    return generate_tt_wrapper(spec, tiles, power=True)


def generate_glsim_harness(spec: dict, dut_instance: str = "dut",
                           sdf_path: Path | str | None = None,
                           tiles: str | None = None,
                           module_name: str | None = None) -> str:
    """The `glsim` gate's own harness (docs/design.md 1.5's `glsim` row): the
    INVERSE of generate_tt_wrapper - a module named exactly `spec['top']`,
    with `spec['ports']`'s own port list (so tb/*.py, written against the
    original RTL, drives and observes it unmodified), instantiating the
    gate-level netlist's top module (`wrapper_name(spec)`) through the same
    tt_pins map read the other way: an original INPUT port drives its TT
    pin(s) (inverted where tt_pins says `~`), an original OUTPUT port is
    read from its TT pin(s) directly. `ena` is tied high (the design is
    always "powered"). `sdf_path`, when given, adds the `$sdf_annotate`
    initial block the SDF-backannotated pass of `glsim` needs, referencing
    `dut_instance` by its LOCAL name - the netlist's own internal instance
    paths inside the SDF are unaffected by whatever this harness is called.

    The harness also carries PAD_RESET_LATENCY_NET, the tile's pad reset
    latency (pad_reset_latency()), for tb/'s padreset helper to read.
    module_name renames the harness: write_sim_frame() uses it, where the
    block's own RTL already holds the name spec['top']. A port a `macros`
    entry binds has no TT pin: an output is read from the RTL wrapper's
    w_<port> net, and an input drives the macro model's pin through its
    drive reg (generate_macro_sim_model), so such a harness is for the RTL
    frame only, never a netlist."""
    problems = validate_tt_pins(spec, tiles)
    if problems:
        raise TTError("tt_pins does not fit the tile: " + "; ".join(problems))
    top = module_name or spec["top"]
    dut_module = wrapper_name(spec)
    ports = spec.get("ports") or {}
    tt_pins = spec["tt_pins"]
    tiles = tiles or spec_tiles(spec)
    budget = pin_budget(tiles, is_analog(spec))

    port_decls: list[str] = []
    body: list[str] = []
    in_bits: dict[str, dict[int, str]] = {"ui_in": {}, "uio_in": {}}
    scalar_assigns: dict[str, str] = {}
    out_reads: list[str] = []

    bound = macro_bound_ports(spec)
    for name, port in sorted(ports.items()):
        width = int(port.get("width", 1))
        direction = port.get("dir")
        vtype = "wire" if width == 1 else f"wire [{width - 1}:0]"
        if name in bound:
            # a macro pin, not a TT pin: reached through the RTL wrapper's
            # own net and generate_macro_sim_model()'s drive reg, so only an
            # RTL frame (write_sim_frame) can carry one
            inst, pin = bound[name]
            if direction == "input":
                port_decls.append(f"    input  {vtype} {name}")
                out_reads.append(f"  always @* {dut_instance}.{inst}."
                                 f"{pin}{MACRO_SIM_DRIVE_SUFFIX} = {name};")
            else:
                port_decls.append(f"    output {vtype} {name}")
                out_reads.append(f"  assign {name} = {dut_instance}.w_{name};")
            continue
        parsed = parse_pin_expr(tt_pins[name])
        if direction == "input":
            port_decls.append(f"    input  {vtype} {name}")
            base = parsed["base"]
            if base in _SCALAR_IN:
                expr = f"~{name}" if parsed["invert"] else name
                scalar_assigns[base] = expr
            else:
                for bit in range(width):
                    src = name if width == 1 else f"{name}[{bit}]"
                    if parsed["invert"]:
                        src = f"~{src}"
                    in_bits[base][parsed["lo"] + bit] = src
        else:
            port_decls.append(f"    output {vtype} {name}")
            base = parsed["base"]
            idx = (f"[{parsed['hi']}:{parsed['lo']}]"
                  if parsed["hi"] != parsed["lo"] else f"[{parsed['hi']}]")
            out_reads.append(f"  assign {name} = tt_{base}{idx};")

    def bus_expr(bus: str) -> str:
        n_bits = budget[bus]
        bits = in_bits[bus]
        return "{" + ", ".join(bits.get(b, "1'b0") for b in reversed(range(n_bits))) + "}"

    # every DUT-side net is `tt_`-prefixed: spec.yaml's own port names are
    # arbitrary (a design can - and counter8 does - call a port `clk`), so
    # an unprefixed local alias for the TT pin of the same name would be a
    # self-referential `wire clk = clk;` the moment tt_pins maps a port
    # straight through.
    body.append(f"  wire [{budget['ui_in'] - 1}:0] tt_ui_in = {bus_expr('ui_in')};")
    body.append(f"  wire [{budget['uio_in'] - 1}:0] tt_uio_in = {bus_expr('uio_in')};")
    body.append(f"  wire [{budget['uo_out'] - 1}:0] tt_uo_out;")
    body.append(f"  wire [{budget['uio_out'] - 1}:0] tt_uio_out;")
    body.append(f"  wire [{budget['uio_oe'] - 1}:0] tt_uio_oe;")
    body.append("  wire tt_ena = 1'b1;")
    body.append(f"  wire [7:0] {PAD_RESET_LATENCY_NET} = "
                f"8'd{pad_reset_latency(spec)};")
    clk_expr = scalar_assigns.get("clk", "1'b0")
    rst_n_expr = scalar_assigns.get("rst_n", "1'b1")
    body.append(f"  wire tt_clk = {clk_expr};")
    body.append(f"  wire tt_rst_n = {rst_n_expr};")
    body.extend(out_reads)
    body.append("")
    body.append("`ifdef USE_POWER_PINS")
    body.append("  wire tt_vpwr = 1'b1;")
    body.append("  wire tt_vgnd = 1'b0;")
    body.append("`endif")
    body.append(f"  {dut_module} {dut_instance} (")
    body.append("      .ui_in(tt_ui_in), .uo_out(tt_uo_out), .uio_in(tt_uio_in),")
    body.append("      .uio_out(tt_uio_out), .uio_oe(tt_uio_oe), .ena(tt_ena),")
    body.append("      .clk(tt_clk), .rst_n(tt_rst_n)")
    # the powered netlist (final/pnl), which is what the tile ships
    body.append("`ifdef USE_POWER_PINS")
    body.append("      , .VPWR(tt_vpwr), .VGND(tt_vgnd)")
    body.append("`endif")
    body.append("  );")
    if sdf_path is not None:
        body.append(f'  initial $sdf_annotate("{sdf_path}", {dut_instance});')

    lines = [
        "/* generated by engine/lib/ttlib.py::generate_glsim_harness - do "
        "not hand-edit. */",
        "`default_nettype none",
        "",
        f"module {top} (",
        ",\n".join(port_decls),
        ");",
        *body,
        "endmodule",
        # restore the DEFAULT default_nettype before whatever else this
        # source file is compiled alongside: `default_nettype none is a
        # standing compiler-directive state in Icarus's one-pass elaboration
        # of every file in a run, not scoped to this file - left at `none`,
        # the GF180 cell library's own gate-level models (which rely on
        # Verilog's implicit net declaration for internal nets, e.g.
        # `not g(MGM_D0, D);` with no prior `wire MGM_D0;`) fail to elaborate
        # ("Net MGM_D0 is not defined in this context") the moment they are
        # compiled after this file, exactly the case check_glsim.py needs
        # (this harness plus the PDK's own verilog in one iverilog run).
        "`default_nettype wire",
        "",
    ]
    return "\n".join(lines)


# the analog cell's instance name in an analog tile's top (check_top_harden
# assembles it; check_cosim frames the same top for its bench)
ANALOG_MACRO_INSTANCE = "u_analog"


def interface_pad_signals(iface: dict) -> set[str]:
    """Lowercase names of interface.yaml's signals marked `pad: true`: a d2a
    signal that goes to the analog macro and ALSO stays on its tt_pins pad
    (debug visibility). Leave them out of macro_top_spec's `crossing`, so
    the top keeps their tt_pins entry."""
    return {str(s["name"]).lower() for s in iface.get("signals") or []
            if s.get("pad") and s.get("direction") == "d2a"}


def macro_top_spec(dspec: dict, macro: dict, crossing,
                   tiles: str | None = None) -> dict:
    """An analog tile's top spec: the digital block's spec.yaml with `macro`
    as its one `macros` entry and the crossing signals (`crossing`, their
    lowercase names) dropped from tt_pins, since they reach the macro, not
    a pad. `tiles` is interface.yaml's, when it names one. check_top_harden
    hardens this spec and check_cosim frames its RTL sim with it, so the two
    see one wrapper."""
    tspec = dict(dspec)
    if tiles:
        tspec["tiles"] = str(tiles)
    tspec["macros"] = [macro]
    tspec["tt_pins"] = {k: v for k, v in (dspec.get("tt_pins") or {}).items()
                        if k.lower() not in crossing}
    return tspec


# generate_macro_sim_model's drive reg for a macro output pin: <pin> + this
MACRO_SIM_DRIVE_SUFFIX = "_sim"


def generate_macro_sim_model(macro: dict, spec: dict) -> str:
    """A hard macro's RTL sim stand-in for the pad frame: a module named
    macro['cell'] with its pins and nothing inside. A pin bound to a block
    output is an input here; one bound to a block input is an output driven
    by the reg <pin>_sim, which generate_glsim_harness sets from the
    harness's own port of that name; each `ua` pin is a 1-bit inout. No
    power pins: the RTL wrapper (power=False) ties none. The macro's own
    behaviour is cosim's to simulate (the bench's bridge, on the harness's
    ports), not this model's."""
    ports = spec.get("ports") or {}
    decls: list[str] = []
    body: list[str] = []
    for pin, port in sorted((macro.get("pins") or {}).items()):
        width = int(ports[port].get("width", 1))
        rng = f" [{width - 1}:0]" if width > 1 else ""
        if ports[port].get("dir") == "input":
            decls.append(f"    output wire{rng} {pin}")
            body.append(f"  reg{rng} {pin}{MACRO_SIM_DRIVE_SUFFIX};")
            body.append(f"  assign {pin} = {pin}{MACRO_SIM_DRIVE_SUFFIX};")
        else:
            decls.append(f"    input  wire{rng} {pin}")
    decls += [f"    inout  wire {pin}" for pin in sorted(macro.get("ua") or {})]
    return "\n".join([
        "/* generated by engine/lib/ttlib.py::generate_macro_sim_model - do "
        "not hand-edit. */",
        "`default_nettype none",
        "",
        f"module {macro['cell']} (",
        ",\n".join(decls),
        ");",
        *body,
        "endmodule",
        "`default_nettype wire",
        "",
    ])


SIM_FRAME_PREFIX = "tt_frame_"


def write_sim_frame(spec: dict, out_dir: Path) -> tuple[list[Path], str] | None:
    """RTL sim through the pad, as the tile ships: the generated wrapper and
    a glsim harness renamed SIM_FRAME_PREFIX + top (the block's RTL already
    holds spec['top']), written under out_dir. Returns (extra sources,
    toplevel) for a cocotb run of tb/ or holdout/ over the block's RTL, so
    a bench sees the same pad reset latency there as glsim shows it on the
    netlist. A tile with hard macros gets each macro's pin-only model
    (generate_macro_sim_model) among the sources, and the harness carries
    the block's macro-bound ports, so cosim's bench drives and reads the
    macro side through the same frame. None when the tile has no pad reset
    synchroniser (pad_reset_latency() is 0): the bench then drives the
    block directly, as before, and the padreset helper reads a latency of
    0."""
    if not pad_reset_latency(spec):
        return None
    if wrapper_name(spec) == spec["top"]:
        return None
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    frame = SIM_FRAME_PREFIX + spec["top"]
    wrapper = out_dir / f"{wrapper_name(spec)}.v"
    harness = out_dir / f"{frame}.v"
    wrapper.write_text(generate_tt_wrapper(spec), encoding="utf-8")
    harness.write_text(generate_glsim_harness(spec, module_name=frame),
                       encoding="utf-8")
    models = []
    for m in spec.get("macros") or []:
        models.append(out_dir / f"{m['cell']}.v")
        models[-1].write_text(generate_macro_sim_model(m, spec),
                              encoding="utf-8")
    return [wrapper, harness, *models], frame


# The per-design override layer: a JSON object of LibreLane keys a fixer
# writes at harden/<HARDEN_OVERRIDE_NAME>, merged LAST into the generated
# config.json (which check_harden.py rewrites on every run, so a hand edit
# of config.json itself never reaches LibreLane).
HARDEN_OVERRIDE_NAME = "config.override.json"
# the tile's vertical-stripe PDN numbers (tile_pdn)
_PDN_KEYS = ("PDN_VOFFSET", "PDN_VWIDTH", "PDN_VSPACING", "PDN_VPITCH")
_TEMPLATE_LOCK_MARKER = "DO NOT CHANGE ANYTHING BELOW THIS POINT"
# Keys the engine sets itself in harden_config(). CLOCK_PERIOD is the
# spec's (clock.period_ns) - relaxing it here would pass timing by moving
# the goalposts; CLOCK_PORT is the spec's too (clock_port(): clock.domains
# through tt_pins), so an override cannot point STA at the wrong pin; and
# PNR_SDC_FILE/SIGNOFF_SDC_FILE are prepare_harden_sdc()'s, so an override
# cannot swap in an SDC that redefines that clock or that timing never sees.
_ENGINE_OWNED_KEYS = frozenset({
    "DESIGN_NAME", "VERILOG_FILES", "DIE_AREA", "FP_DEF_TEMPLATE", "VDD_PIN",
    "GND_PIN", "RT_MAX_LAYER", "PDK_ROOT", "TIMING_VIOLATION_CORNERS",
    "CLOCK_PERIOD", "CLOCK_PORT", "PDK", "STD_CELL_LIBRARY",
    "PNR_SDC_FILE", "SIGNOFF_SDC_FILE",
    # macro_config()'s keys: spec.yaml `macros` owns the hard macros.
    "MACROS", "PDN_MACRO_CONNECTIONS", "PDN_CFG", "MAGIC_EXT_USE_GDS",
    "EXTRA_SPICE_MODELS", "PDN_HORIZONTAL_HALO", "PDN_VERTICAL_HALO",
    "FP_PDN_HORIZONTAL_HALO", "FP_PDN_VERTICAL_HALO",
    # layers_rc()'s: the PDK's wire R in the liberty's ohm, never retyped
    "LAYERS_RC",
    # what check_top_harden places a macro against (tile_power_stripes)
    *_PDN_KEYS, *(f"FP_{k}" for k in _PDN_KEYS),
})


def template_locked_keys() -> frozenset[str]:
    """Every key the vendored template lists after its own "DO NOT CHANGE
    ANYTHING BELOW THIS POINT" comment - read in file order (json.loads
    alone collapses the repeated "//" keys that carry the marker)."""
    pairs = json.loads(TEMPLATE_CONFIG.read_text(encoding="utf-8"),
                       object_pairs_hook=list)
    locked, below = set(), False
    for key, value in pairs:
        if key == "//":
            below = below or (isinstance(value, str)
                              and _TEMPLATE_LOCK_MARKER in value)
        elif below:
            locked.add(key)
    if not below:
        raise TTError(f"{TEMPLATE_CONFIG}: no {_TEMPLATE_LOCK_MARKER!r} "
                      "marker - cannot tell which keys the template locks")
    return frozenset(locked)


def forbidden_override_keys() -> frozenset[str]:
    """Keys a harden override may not set: the template's locked keys, the
    engine's own, and the vendored tech.py's PDK keys."""
    return (template_locked_keys() | _ENGINE_OWNED_KEYS
            | frozenset(gf180_tech().librelane_config))


def load_harden_override(path: Path) -> dict:
    """The override object at `path` ({} when the file is absent), refused
    with a TTError whose message is the remediation when it is not a JSON
    object or names a forbidden key. `"//"` comment keys are dropped, the
    template's own convention."""
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise TTError(f"{path} is not valid JSON ({exc}) - fix it or delete "
                      "it, then re-run harden") from exc
    if not isinstance(data, dict):
        raise TTError(f"{path} must be a JSON object of LibreLane keys "
                      f"(got {type(data).__name__}) - e.g. "
                      '{"RUN_POST_GRT_RESIZER_TIMING": 1}')
    data.pop("//", None)
    if LAYERS_RC_SCALE_KEY in data:
        layers_rc_scale(data[LAYERS_RC_SCALE_KEY], str(path))
    bad = sorted(set(data) & forbidden_override_keys())
    if bad:
        raise TTError(
            f"{path} sets {bad}, which the engine or the TT template owns "
            "(tile/PDK keys, the design's own file list, the template's "
            "DO-NOT-CHANGE block, and CLOCK_PERIOD - the clock target is "
            "spec.yaml's clock.period_ns and is not relaxed through the "
            "harden config - CLOCK_PORT, which is spec.yaml's "
            "clock.domains mapped through tt_pins, and PNR_SDC_FILE/"
            "SIGNOFF_SDC_FILE, which the engine builds from harden/"
            f"{HARDEN_SDC_NAME}). Remove those keys; a "
            "timing fix goes through resizer/placement keys or the RTL, a "
            "period or clock-pin change through spec_edit, other clocks "
            f"and false paths through harden/{HARDEN_SDC_NAME}.")
    return data


# Repair settings that let the physical flow meet the limits the `timing`
# gate signs off (MAX_CAPACITANCE_CONSTRAINT 0.2 pF, MAX_TRANSITION_CONSTRAINT
# 3 ns, at every STA corner). Both gaps showed up on a 37-flop block whose
# setup/hold slack was large:
# - TritonCTS builds every H-tree buffer from CTS_ROOT_BUFFER, and the PDK
#   default clkbuf_16 has a 0.022 pF input, so 8 trunk buffers plus wire put
#   0.205 pF on the root's output. repair_design never touches clock nets,
#   and under a 0.2 pF limit a clkbuf_16 can drive no more than a clkbuf_8
#   can, so it only doubles the load it puts on its own driver.
# - RUN_POST_GRT_DESIGN_REPAIR is off by default, so slew was only repaired on
#   placement-estimated parasitics; after routing, a fanout buffer on a
#   10-load net went over 3 ns at the ss corner. The post-GRT pass repairs
#   the same limits against routed parasitics.
SIGNOFF_REPAIR_CONFIG = {
    "CTS_ROOT_BUFFER": "gf180mcu_fd_sc_mcu7t5v0__clkbuf_8",
    "RUN_POST_GRT_DESIGN_REPAIR": True,
}


_CLOCK_IN_BASES = {"clk", "ui_in", "uio_in"}


def primary_domain(spec: dict) -> str | None:
    """The clock domain harden's CLOCK_PORT carries: spec.yaml's
    `clock.primary` when set, else the one entry of `clock.domains`. None
    when the spec names no domain. TTError, never a guess, when several
    domains are named and `clock.primary` is not (list order is not a
    choice anyone made), or when `clock.primary` is not one of them."""
    clock = spec.get("clock") or {}
    domains = clock.get("domains") or []
    if not isinstance(domains, list) or not domains:
        return None
    primary = clock.get("primary")
    if primary is None:
        if len(domains) > 1:
            raise TTError(
                f"clock.domains {domains} names more than one clock and "
                "clock.primary is not set - harden will not guess which one "
                "CLOCK_PORT carries. Set clock.primary to the domain the "
                "spec's clock.period_ns constrains, and put the other clocks "
                f"in harden/{HARDEN_SDC_NAME}")
        primary = domains[0]
    if primary not in domains:
        raise TTError(f"clock.primary {primary!r} is not one of "
                      f"clock.domains {domains}")
    return primary


def clock_port(spec: dict) -> str | None:
    """The wrapper's top-level port that carries the spec's primary clock
    (primary_domain()), for LibreLane's CLOCK_PORT: that domain mapped
    through `tt_pins` - `clk` for a block clocked by the tile's clk pin,
    `ui_in[0]` for one clocked by a spare input bit (an msde divider fed by
    a ring oscillator). An inverting `~` map still enters on that pin.
    None when the spec names no domain, or its domain has no tt_pins entry
    (a clock a hard macro drives): the template's `clk` then stands, and a
    design it leaves unclocked shows up as the timing gate's
    clock_unconstrained finding. TTError when primary_domain() refuses or
    on a mapping that is not one input bit. The other domains are not
    constrained here: they go in the design SDC (design_sdc_problems())."""
    primary = primary_domain(spec)
    if primary is None:
        return None
    return _domain_port(spec, primary)


def _domain_port(spec: dict, domain: str) -> str | None:
    expr = (spec.get("tt_pins") or {}).get(domain)
    if expr is None:
        return None
    pin = parse_pin_expr(expr)
    if pin["base"] not in _CLOCK_IN_BASES or pin["hi"] != pin["lo"]:
        raise TTError(f"clock domain {domain!r} maps to tt_pins {expr!r}; "
                      "a clock must map to clk or one ui_in/uio_in bit")
    if pin["hi"] is None:
        return pin["base"]
    return f"{pin['base']}[{pin['hi']}]"


# The design SDC (docs/design.md 1.5's harden row): a hand-written file at
# harden/<HARDEN_SDC_NAME>, against the wrapper's ports, that adds what the
# spec's one clock cannot say - the other clock.domains, generated clocks,
# false paths. check_harden.py never hands it to LibreLane alone: it writes
# harden/<FLOW_SDC_NAME> (flow_sdc_text()) on every run, which sources
# LibreLane's own base SDC first - the primary clock on CLOCK_PORT at the
# spec's CLOCK_PERIOD, I/O delays, drive and load, exactly what a
# single-clock harden gets - then this file, and points PNR_SDC_FILE and
# SIGNOFF_SDC_FILE at it. The timing gate reads that same file per corner,
# under the run's resolved config, as LibreLane's signoff STA does, so the
# two cannot disagree.
HARDEN_SDC_NAME = "constraints.sdc"
FLOW_SDC_NAME = "flow.sdc"
_SDC_CLOCK_CMDS = ("create_clock", "create_generated_clock")


def _sdc_commands(text: str) -> list[str]:
    """`text`'s commands, one string each: comments dropped and
    backslash-continued lines joined."""
    joined = re.sub(r"\\\n", " ", text.replace("\r\n", "\n"))
    return [line.strip() for line in joined.split("\n")
            if line.strip() and not line.strip().startswith("#")]


def _sdc_names(cmd: str) -> tuple[str | None, set[str]]:
    """A create_clock/create_generated_clock command's -name and the ports
    it puts the clock on (a generated clock's -source ports are not)."""
    name = re.search(r"-name\s+(\{[^}]*\}|\S+)", cmd)
    name = name.group(1).strip("{}\"") if name else None
    body = re.sub(r"-source\s+\[[^\]]*\]", " ", cmd)
    ports = set()
    for arg in re.findall(r"\[\s*get_ports\s+(.*?)\]\s*(?:$|\s|-)", body):
        for tok in arg.replace("{", " ").replace("}", " ").split():
            ports.add(tok.replace("\\", "").strip("\""))
    return name, ports


def design_sdc_problems(spec: dict, text: str) -> list[str]:
    """What is wrong with a design SDC's text for this spec; [] when it may
    be used. The file may not define a clock on the primary's port or under
    its name - base.sdc already does, at the spec's period, and a second
    definition would move that goalpost - and every other clock.domains
    entry must get a clock in it (by -name, or on the port tt_pins maps it
    to), so no domain is hardened unconstrained."""
    primary = primary_domain(spec)
    port = clock_port(spec)
    # base.sdc names the primary clock after CLOCK_PORT; the template's
    # `clk` stands when the spec maps no port.
    primary_name = port or "clk"
    names, clocked_ports, problems = set(), set(), []
    for cmd in _sdc_commands(text):
        verb = cmd.split()[0]
        if verb not in _SDC_CLOCK_CMDS:
            continue
        name, ports = _sdc_names(cmd)
        if name is not None:
            names.add(name)
        if verb == "create_clock":
            clocked_ports |= ports
        if name == primary_name or primary_name in ports:
            problems.append(
                f"{verb} on the primary clock ({primary_name!r}, domain "
                f"{primary!r}): that clock is spec.yaml's clock.period_ns, "
                "which LibreLane's base SDC already defines - remove it "
                "here, and change the period through spec_edit")
    for domain in (spec.get("clock") or {}).get("domains") or []:
        if domain == primary:
            continue
        dport = _domain_port(spec, domain)
        if domain not in names and (dport is None
                                    or dport not in clocked_ports):
            where = f" or on its port {dport}" if dport else ""
            problems.append(
                f"clock domain {domain!r} has no clock in harden/"
                f"{HARDEN_SDC_NAME} - add a create_clock (or "
                f"create_generated_clock) named {domain!r}{where}, or it "
                "is hardened unconstrained")
    return problems


def flow_sdc_text(design_sdc: Path) -> str:
    """harden/<FLOW_SDC_NAME>: LibreLane's base SDC, then the design's,
    then the clock uncertainty, transition and propagation base.sdc gave
    the primary clock, over every clock so the design's get the same."""
    return f"""\
# Generated by check_harden.py on every run - edit {HARDEN_SDC_NAME}, not this.
# LibreLane's base SDC: the primary clock (CLOCK_PORT at CLOCK_PERIOD, both
# spec.yaml's), I/O delays, drive and load - what a one-clock harden gets.
source $::env(SCRIPTS_DIR)/base.sdc
# The design's other clocks, generated clocks and exceptions, beside this
# file in the design directory (no machine's path written here).
source "$::env(DESIGN_DIR)/{Path(design_sdc).name}"
set_clock_uncertainty $::env(CLOCK_UNCERTAINTY_CONSTRAINT) [all_clocks]
set_clock_transition $::env(CLOCK_TRANSITION_CONSTRAINT) [all_clocks]
if {{ [info exists ::env(OPENLANE_SDC_IDEAL_CLOCKS)] && $::env(OPENLANE_SDC_IDEAL_CLOCKS) }} {{
    unset_propagated_clock [all_clocks]
}} else {{
    set_propagated_clock [all_clocks]
}}
"""


def prepare_harden_sdc(spec: dict, harden_dir: Path,
                       out_dir: Path | None = None) -> Path | None:
    """The SDC harden runs on: harden/<FLOW_SDC_NAME>, (re)written from
    harden/<HARDEN_SDC_NAME> when the design has one, else None (and a
    stale flow.sdc removed) so LibreLane's base SDC stands alone, as it
    always has for one clock. TTError when the design SDC has
    design_sdc_problems(), or when the spec names more than one clock
    domain and there is no design SDC: that design is refused, never
    hardened against its primary clock alone. `out_dir` (default
    harden_dir) is where flow.sdc goes: the synth gate's own LibreLane
    run writes its copy under synth/."""
    harden_dir = Path(harden_dir)
    design_sdc = harden_dir / HARDEN_SDC_NAME
    flow_sdc = Path(out_dir or harden_dir) / FLOW_SDC_NAME
    domains = (spec.get("clock") or {}).get("domains") or []
    primary_domain(spec)
    if not design_sdc.is_file():
        if isinstance(domains, list) and len(domains) > 1:
            raise TTError(
                f"clock.domains {domains} names more than one clock but "
                f"harden/{HARDEN_SDC_NAME} does not exist - harden "
                "constrains only the primary clock itself, so write that "
                "file with the other clocks, generated clocks and false "
                "paths (against the TT wrapper's ports) rather than harden "
                "them unconstrained")
        flow_sdc.unlink(missing_ok=True)
        return None
    problems = design_sdc_problems(
        spec, design_sdc.read_text(encoding="utf-8", errors="replace"))
    if problems:
        raise TTError(f"harden/{HARDEN_SDC_NAME}: " + "; ".join(problems))
    if flow_sdc.parent.resolve() != harden_dir.resolve():
        # flow.sdc sources the design SDC from its own design directory
        (flow_sdc.parent / HARDEN_SDC_NAME).write_bytes(design_sdc.read_bytes())
    flow_sdc.write_text(flow_sdc_text(design_sdc), encoding="utf-8")
    return flow_sdc


def harden_config(spec: dict, rtl_files: list[Path], wrapper_path: Path,
                  pdk_root: Path, tiles: str | None = None,
                  override: dict | None = None,
                  flow_sdc: Path | None = None) -> dict:
    """The merged LibreLane config.json: the vendored template's own
    defaults, overlaid with this design's DESIGN_NAME/VERILOG_FILES/
    DIE_AREA/FP_DEF_TEMPLATE/clock (period and clock_port()'s CLOCK_PORT,
    docs/design.md 1.5's harden row) and the
    vendored tech.py's gf180mcuD-specific keys (LIB_SYNTH, STA_CORNERS,
    ...) - the same three layers project.py's own create_user_config()/
    golden_harden() apply, read from the files this module vendors rather
    than retyped - then `override` (load_harden_override()'s result, the
    per-design harden/config.override.json) last. `flow_sdc`
    (prepare_harden_sdc()'s result) becomes PNR_SDC_FILE and
    SIGNOFF_SDC_FILE; without one LibreLane's base SDC stands, and a spec
    naming more than one clock domain raises TTError. LAYERS_RC is
    layers_rc()'s: the PDK's own, with res in ohm (issue #398), plus any
    corners the override's LAYERS_RC_SCALE multiplies (issue #582). A
    forbidden key in `override` raises TTError even when it did not come
    through load_harden_override()."""
    override = dict(override or {})
    override.pop("//", None)
    bad = sorted(set(override) & forbidden_override_keys())
    if bad:
        raise TTError(f"harden override sets engine/template-owned keys "
                      f"{bad} - remove them from harden/"
                      f"{HARDEN_OVERRIDE_NAME}")
    config = load_template_config()
    tech = gf180_tech()
    tiles = tiles or spec_tiles(spec)
    clock = spec.get("clock") or {}
    period = clock.get("period_ns")
    config.update({
        "DESIGN_NAME": wrapper_name(spec),
        "VERILOG_FILES": [str(p) for p in [*rtl_files, wrapper_path]],
        "DIE_AREA": tile_die_area(tiles),
        "FP_DEF_TEMPLATE": str(def_template_path(tiles, is_analog(spec))),
        "VDD_PIN": "VPWR",
        "GND_PIN": "VGND",
        "RT_MAX_LAYER": tech.project_top_metal_layer,
        "PDK_ROOT": str(pdk_root),
        # GF180's own PDK default (TIMING_VIOLATION_CORNERS: ["*tt*"])
        # makes LibreLane's OWN Checker.SetupViolations/MaxCap/MaxSlew
        # steps raise a deferred FlowError (harden exits 2) the moment the
        # NOMINAL corner alone misses timing - found running a shrunk-
        # clock-period fault (M4, docs/design.md "### M4."): a design that
        # cannot meet a bad period is not a placement/routing failure, and
        # docs/design.md's own M4 done-criteria list `harden` and `timing`
        # as six SEPARATE gates - `timing` (check_timing.py) is the real,
        # complete signoff, checking EVERY corner in STA_CORNERS, not just
        # the wildcarded nominal one. `[""]` is TimingViolations' own
        # documented "match no corners" convention - it turns LibreLane's
        # internal checker informational (still visible as a WARN in
        # flow.log) instead of flow-ending, so `harden` passing means "a
        # valid GDS came out", exactly what it is meant to mean.
        "TIMING_VIOLATION_CORNERS": [""],
    })
    if isinstance(period, (int, float)):
        config["CLOCK_PERIOD"] = float(period)
    port = clock_port(spec)
    if port is not None:
        config["CLOCK_PORT"] = port
    if flow_sdc is not None:
        config["PNR_SDC_FILE"] = str(flow_sdc)
        config["SIGNOFF_SDC_FILE"] = str(flow_sdc)
    elif isinstance(clock.get("domains"), list) and len(clock["domains"]) > 1:
        raise TTError(f"clock.domains {clock['domains']} names more than "
                      "one clock and no design SDC was given - harden "
                      "refuses rather than constrain the primary alone")
    config.update(tech.librelane_config)
    config["LAYERS_RC"] = scale_layers_rc(
        layers_rc(pdk_root / PDK_NAME),
        layers_rc_scale(override.pop(LAYERS_RC_SCALE_KEY, None),
                        "harden override"))
    config.update(SIGNOFF_REPAIR_CONFIG)
    macros = spec.get("macros") or []
    if macros:
        config.update(macro_config(macros))
    # an override's RSZ_DONT_TOUCH_RX (a clock pad) adds to the engine's
    if "RSZ_DONT_TOUCH_RX" in override and "RSZ_DONT_TOUCH_RX" in config:
        override = {**override, "RSZ_DONT_TOUCH_RX": merge_rx(
            config["RSZ_DONT_TOUCH_RX"], override["RSZ_DONT_TOUCH_RX"])}
    config.update(override)
    return config


# A routing layer's resistance per um, in ohm: below this LAYERS_RC's res
# can't be ohm/um (gf180's thinnest metal is ~0.1-0.4 ohm/um, its thick
# top metal ~0.01-0.08), above the high bound it isn't a metal at all.
_WIRE_R_OHM_PER_UM = (2e-3, 10.0)
_LAYERS_RC_LINE = re.compile(
    r'^\s*dict\s+set\s+::env\(LAYERS_RC\)\s+"?([^"\s]+)"?\s+(\S+)\s+'
    r'(res|cap)\s+(\S+)', re.MULTILINE)


def layers_rc(pdk_dir: Path) -> dict:
    """LAYERS_RC as LibreLane's config.json takes it ({corner: {layer:
    {res, cap}}}), read from the PDK's LibreLane config.tcl (pdk_dir is the
    gf180mcuD directory) with res in ohm/um. OpenROAD's set_layer_rc reads
    res in the liberty's resistance unit, which is 1 ohm for gf180, but the
    PDK copies its values from ORFS's setRC.tcl in kohm/um - so the flow's
    own estimate saw every wire 1000x too short in R (issue #398). A res
    already in ohm/um is kept as it is; one that is plausible in neither
    unit raises TTError rather than estimate parasitics from it. cap (pF/um,
    the liberty's unit) is kept as the PDK gives it."""
    cfg = pdk_dir / "libs.tech" / "librelane" / "config.tcl"
    if not cfg.is_file():
        raise TTError(f"no PDK LibreLane config at {cfg}")
    rc: dict = {}
    for corner, layer, kind, value in _LAYERS_RC_LINE.findall(
            cfg.read_text(encoding="utf-8", errors="replace")):
        rc.setdefault(corner, {}).setdefault(layer, {})[kind] = float(value)
    res = [v["res"] for layers in rc.values() for v in layers.values()
           if "res" in v]
    if not res:
        raise TTError(f"{cfg}: no LAYERS_RC res, so the flow's wire "
                      "parasitics estimate has nothing to stand on")
    lo, hi = _WIRE_R_OHM_PER_UM
    if all(lo <= r <= hi for r in res):
        scale = 1.0
    elif all(lo <= r * 1000 <= hi for r in res):
        scale = 1000.0  # kohm/um (ORFS setRC.tcl's unit) to ohm/um
    else:
        raise TTError(f"{cfg}: LAYERS_RC res {sorted(res)} is a metal's "
                      f"{lo}-{hi} ohm/um neither as ohm nor as kohm - "
                      "check the PDK's units before hardening against it")
    for layers in rc.values():
        for v in layers.values():
            if "res" in v:
                v["res"] = float(f"{v['res'] * scale:.6g}")
    return rc


# An override's per-corner multiplier on the PDK's own wire R and C
# ({corner wildcard: {"res": f, "cap": f}}). The global-route estimate uses
# one RC for every corner, so at the max-RC extraction corners it runs low:
# on riscv two single-load nets were estimated at 1.7 ns and signed off at
# 3.1-3.2 ns at max_ss_125C_3v00 (issue #582). The engine pops the key
# before LibreLane sees it, and factors below 1 are refused: the scale can
# only make repair more pessimistic, never relax what timing signs off.
LAYERS_RC_SCALE_KEY = "LAYERS_RC_SCALE"
_LAYERS_RC_SCALE_MAX = 3.0


def layers_rc_scale(scale, where: str) -> dict:
    """`scale` ({corner wildcard: {"res": f, "cap": f}}, either factor
    optional) checked and returned; None is {}. A factor that is not a
    number in 1.0..3.0, an unknown kind, or an empty corner raises TTError
    naming `where`."""
    if scale is None:
        return {}
    usage = (f'{where}: {LAYERS_RC_SCALE_KEY} must be an object like '
             '{"max_*": {"res": 1.1, "cap": 1.4}}')
    if not isinstance(scale, dict) or not scale:
        raise TTError(usage)
    out: dict = {}
    for corner, factors in scale.items():
        if not (isinstance(corner, str) and corner.strip()
                and isinstance(factors, dict) and factors
                and set(factors) <= {"res", "cap"}):
            raise TTError(f"{usage} (got {corner!r}: {factors!r})")
        for kind, f in factors.items():
            ok = (isinstance(f, (int, float)) and not isinstance(f, bool)
                  and 1.0 <= f <= _LAYERS_RC_SCALE_MAX)
            if not ok:
                raise TTError(
                    f"{where}: {LAYERS_RC_SCALE_KEY} {corner} {kind} {f!r} "
                    f"is outside 1.0..{_LAYERS_RC_SCALE_MAX} - it may only "
                    "make the wire estimate more pessimistic")
        out[corner] = {k: float(v) for k, v in factors.items()}
    return out


def scale_layers_rc(rc: dict, scale: dict) -> dict:
    """`rc` (layers_rc()'s) with one more corner per `scale` entry: the
    PDK's "*" layers with res and cap multiplied. LibreLane applies the
    corner wildcards in order, so a scaled corner overrides "*"."""
    if not scale:
        return rc
    base = rc.get("*")
    if not base:
        raise TTError(f"{LAYERS_RC_SCALE_KEY} needs the PDK's \"*\" "
                      "LAYERS_RC to scale, and it has none")
    out = dict(rc)
    for corner, f in scale.items():
        out[corner] = {
            layer: {k: float(f"{v * f.get(k, 1.0):.6g}")
                    for k, v in vals.items()}
            for layer, vals in base.items()}
    return out


# gf180's 7-track standard-cell site width: the core's margins count in it
SITE_WIDTH_UM = 0.56


def tile_pdn(pdk_root: Path) -> dict[str, float]:
    """The tile's vertical-stripe PDN numbers ({PDN_VOFFSET, PDN_VWIDTH,
    PDN_VSPACING, PDN_VPITCH} um): the PDK's LibreLane config.tcl
    (pdk_root is the gf180mcuD directory) under the vendored template's
    FP_PDN_* overrides, as LibreLane resolves them."""
    cfg = pdk_root / "libs.tech" / "librelane" / "config.tcl"
    if not cfg.is_file():
        raise TTError(f"no PDK LibreLane config at {cfg}")
    text = cfg.read_text(encoding="utf-8", errors="replace")
    template = load_template_config()
    pdn = {}
    for key in _PDN_KEYS:
        value = template.get(f"FP_{key}", template.get(key))
        if value is None:
            m = re.search(rf"^\s*set\s+::env\({key}\)\s+(\S+)", text,
                          re.MULTILINE)
            if m is None:
                raise TTError(f"{cfg}: no {key}, so the tile's power "
                              "stripes can't be placed")
            value = m.group(1)
        pdn[key] = float(value)
    return pdn


def tile_power_stripes(die_area: str,
                       pdn: dict[str, float]) -> list[tuple[str, float]]:
    """The tile's vertical Metal4 PDN stripes, as (VPWR|VGND, centre x um),
    the way LibreLane's pdn_cfg.tcl lays them out (pdn is tile_pdn's): a
    VPWR stripe every PDN_VPITCH from the core's left edge (the template's
    LEFT_MARGIN_MULT sites) plus PDN_VOFFSET, its VGND PDN_VWIDTH +
    PDN_VSPACING to the right, each while it fits in the core."""
    template = load_template_config()
    _x0, _y0, dx, _dy = (float(v) for v in die_area.split())
    left = float(template.get("LEFT_MARGIN_MULT", 0)) * SITE_WIDTH_UM
    right = dx - float(template.get("RIGHT_MARGIN_MULT", 0)) * SITE_WIDTH_UM
    half = pdn["PDN_VWIDTH"] / 2
    step = pdn["PDN_VWIDTH"] + pdn["PDN_VSPACING"]
    stripes, x = [], left + pdn["PDN_VOFFSET"]
    while x + half <= right:
        stripes.append(("VPWR", round(x, 3)))
        if x + step + half <= right:
            stripes.append(("VGND", round(x + step, 3)))
        x += pdn["PDN_VPITCH"]
    return stripes


# The TT GF180 tile has no Metal5 stripes and an analog macro's power pins
# are Metal3 straps (docs/spikes/macro_harden.md), so LibreLane's default
# macro grid (Metal4-Metal5 only) needs one more connection.
MACRO_PDN_CFG = Path(__file__).resolve().parent / "macro_pdn.tcl"
# The PDN's halo around a macro (LibreLane's own default, set here so the
# placement that has to fit it - check_top_harden.supply_reach - and the
# harden use one number): OpenROAD grows each of the macro's obstructions
# by it, as well as the layer's spacing, before it cuts the tile's stripes
MACRO_PDN_HALO_UM = 10.0


# The nets that run from an analog macro's pin straight to its ua pad, which
# LibreLane's resizer must leave alone: a buffer on one would put a digital
# cell in the analog path, and the post-GRT repair_design that
# SIGNOFF_REPAIR_CONFIG turns on stops on such a net instead - "[RSZ-0074]
# failed to build tree from global routes: found route to 1 pins, expected 0"
# (the net joins a top-level inout pad to a LEF-only macro pin).
ANALOG_NET_RX = r"^ua\[\d+\]$"


def macro_config(macros: list[dict]) -> dict:
    """LibreLane's keys for hard macros (the spike's recipe,
    docs/spikes/macro_harden.md): MACROS, their power hookup, and a GDS-based
    final extraction so the macro's transistors - not a LEF blackbox - reach
    LVS, which gets each macro's .subckt to compare them against. On an
    analog tile the ua pad nets are also don't-touch for the resizer
    (ANALOG_NET_RX)."""
    return {
        "MACROS": {m["cell"]: {
            "gds": [m["files"]["gds"]], "lef": [m["files"]["lef"]],
            "vh": [m["files"]["vh"]], "spice": [m["files"]["spice"]],
            # one liberty per PVT (macrolib), not EXTRA_LIBS: LibreLane loads
            # those into every corner
            **({"lib": {f"*_{k[4:]}": [v] for k, v in m["files"].items()
                        if k.startswith("lib_")}}
               if any(k.startswith("lib_") for k in m["files"]) else {}),
            "instances": {m["instance"]: {
                "location": list(m["location"]),
                "orientation": m.get("orientation", "N")}},
        } for m in macros},
        # <instance regex> <vdd net> <gnd net> <macro vdd pin> <macro gnd pin>
        "PDN_MACRO_CONNECTIONS": [
            f"{m['instance']} VPWR VGND {m['power']['vdd']} {m['power']['vss']}"
            for m in macros],
        "PDN_CFG": str(MACRO_PDN_CFG),
        "PDN_HORIZONTAL_HALO": MACRO_PDN_HALO_UM,
        "PDN_VERTICAL_HALO": MACRO_PDN_HALO_UM,
        "MAGIC_EXT_USE_GDS": True,
        "EXTRA_SPICE_MODELS": [m["files"]["spice"] for m in macros],
        **({"RSZ_DONT_TOUCH_RX": dont_touch_rx(macros)}
           if dont_touch_rx(macros) else {}),
    }


def dont_touch_rx(macros: list[dict]) -> str | None:
    """RSZ_DONT_TOUCH_RX for the macros' nets, or None: the ua pad nets
    (ANALOG_NET_RX) and each macro's `dont_touch_nets` ({pin: net},
    check_top_harden: the net on each non-clock output pin, read from the
    synthesized netlist). repair_design has no
    convergence guard: a net whose driver's own edge is above the repair
    target (the load's max_transition less DESIGN_REPAIR_MAX_SLEW_PCT) gets
    the same wire buffer again until the job runs out of memory (#191).
    Don't-touch, signoff STA reports the real slew and the top harden fails
    on it (max_slew_violation). A clock output stays repairable for CTS.
    Each net is matched by its whole name, never guessed from the pin's:
    synthesis keeps whichever alias it likes (`u_sensor_counted_digital.
    osc_out`, the top's `w_osc_out`, a renamed submodule wire)."""
    parts = [ANALOG_NET_RX] if any(m.get("ua") for m in macros) else []
    nets = sorted({n for m in macros
                   for n in (m.get("dont_touch_nets") or {}).values()})
    if nets:
        parts.append("^(?:" + "|".join(odb_name_rx(n) for n in nets) + ")$")
    return merge_rx(*parts)


def odb_name_rx(net: str) -> str:
    """A regex for one netlist net name as OpenROAD may print it: a bracket
    in an escaped identifier comes back escaped (`a\\[0\\]`)."""
    return re.escape(net).replace(r"\[", r"\\?\[").replace(r"\]", r"\\?\]")


def merge_rx(*rxs: str | None) -> str | None:
    """One regex matching what any of rxs does (None and the empty "^$" aside)."""
    rxs = [r for r in rxs if r and r != "^$"]
    return "|".join(f"(?:{r})" for r in rxs) if len(rxs) > 1 else (
        rxs[0] if rxs else None)


ENGINE_DIR = Path(__file__).resolve().parents[1]


def portable_config(config: dict, harden_dir: Path) -> dict:
    """The harden config as harden/config.json keeps it: no machine's
    path in it. A path in the workspace becomes LibreLane's `dir::`, relative
    to harden/ (the design directory); an engine file (the tile's DEF
    template, macro_pdn.tcl) is copied into harden/ and named there, as the
    TT wrapper is; PDK_ROOT goes, since check_harden passes it on the
    command line. A path anywhere else (an override's own) stays as given.
    The copies are written here: call it where the config is."""
    harden_dir = Path(os.path.abspath(harden_dir))
    ws = harden_dir.parent
    copied: dict[str, Path] = {}

    def sub(v):
        if isinstance(v, list):
            return [sub(x) for x in v]
        if isinstance(v, dict):
            return {k: sub(x) for k, x in v.items()}
        if not isinstance(v, str) or not v.startswith("/"):
            return v
        p = Path(os.path.abspath(v))
        if p.is_relative_to(ws):
            return "dir::" + Path(os.path.relpath(p, harden_dir)).as_posix()
        p = p.resolve()
        if p.is_relative_to(ENGINE_DIR) and p.is_file():
            if copied.setdefault(p.name, p) != p:
                raise TTError(f"two engine files named {p.name} in the "
                              f"harden config: {copied[p.name]} and {p}")
            dst = harden_dir / p.name
            data = p.read_bytes()
            if not dst.is_file() or dst.read_bytes() != data:
                dst.write_bytes(data)
            return f"dir::{p.name}"
        return v
    return {k: sub(v) for k, v in config.items() if k != "PDK_ROOT"}


def stdcell_liberty_path(corner: str, pdk_root: Path) -> Path:
    """The PDK's own standard-cell liberty for one of LibreLane's corner
    names (e.g. 'max_ss_125C_3v00'), resolved from the vendored tech.py's
    own `librelane_config["LIB"]` map - never a second, hand-typed copy of
    those filenames. LibreLane's corner names are `<bucket>_<pvt>` (bucket
    in nom/min/max, a SPEF grouping only - the same three .lib files serve
    every bucket); `LIB` keys on `*_<pvt>` for exactly that reason.

    This is deliberately NOT `final/lib/<corner>/tt_um_<top>__<corner>.lib`
    - that file is the HARDENED MACRO's own abstracted timing model (what a
    parent design would read to use this block as an IP macro), not the
    standard-cell library the gate-level netlist inside it needs linked."""
    tech = gf180_tech()
    _, _, pvt = corner.partition("_")
    entries = tech.librelane_config.get("LIB", {}).get(f"*_{pvt}")
    if not entries:
        raise TTError(f"no LIB entry for corner {corner!r} (pvt {pvt!r}) "
                      "in the vendored tech.py's librelane_config")
    value = entries[0]
    prefix = "pdk_dir::"
    if not value.startswith(prefix):
        raise TTError(f"unexpected LIB path shape (no {prefix!r} prefix): {value!r}")
    return Path(pdk_root) / PDK_NAME / value[len(prefix):]


# info.yaml's pinout key for each tt_pins bus (#508): uio_in, uio_out
# and uio_oe all name the same pad
_PINOUT_KEY = {"ui_in": "ui", "uo_out": "uo", "uio_in": "uio",
               "uio_out": "uio", "uio_oe": "uio"}


def info_title(spec: dict) -> str:
    """info.yaml's project.title, the heading of TT's datasheet: the spec's
    `title` (#662), else its top."""
    title = spec.get("title")
    if isinstance(title, str) and title.strip():
        return " ".join(title.split())
    return spec.get("top", "")


def info_clock_hz(spec: dict) -> int:
    """info.yaml's project.clock_hz for `spec`: the clock the design runs
    at, clock.operating_hz when the spec gives one (a constraint tighter
    than the design's clock, for slack, is not its clock: #645), else
    round(1e9 / period_ns); 0 when the spec has no clock (#508)."""
    clock = spec.get("clock")
    if not isinstance(clock, dict):
        return 0
    hz = clock.get("operating_hz")
    if isinstance(hz, int) and not isinstance(hz, bool) and hz > 0:
        return hz
    period = clock.get("period_ns")
    if not period:
        return 0
    return round(1e9 / float(period))


def tt_pinout_ports(spec: dict) -> dict[str, list[tuple[str, str]]]:
    """{pinout key ('ui[3]'): [(port, its bit as written)]} for every bit
    a tt_pins entry names, in pad order (#508). A port one bit wide is
    written bare, a wider one with its bit ('ui_in[3]'). An entry that
    does not parse is left out: spec_lint refuses it."""
    ports = spec.get("ports") or {}
    out: dict[str, list[tuple[str, str]]] = {}
    for name, expr in (spec.get("tt_pins") or {}).items():
        try:
            parsed = parse_pin_expr(expr)
        except TTError:
            continue
        key = _PINOUT_KEY.get(parsed["base"])
        if key is None:
            continue
        port = ports.get(name) if isinstance(ports.get(name), dict) else {}
        wide = int(port.get("width", 1)) > 1
        for k in range(parsed["lo"], parsed["hi"] + 1):
            label = f"{name}[{k - parsed['lo']}]" if wide else name
            out.setdefault(f"{key}[{k}]", []).append((name, label))
    order = {"ui": 0, "uo": 1, "uio": 2}

    def rank(key: str):
        bus, _, bit = key.partition("[")
        return order[bus], int(bit.rstrip("]"))
    return {k: out[k] for k in sorted(out, key=rank)}


def info_pinout(spec: dict) -> dict[str, str]:
    """info.yaml's pinout: each tt_pins bit's ports, then the ua pins."""
    pinout = {key: ", ".join(label for _, label in names)
              for key, names in tt_pinout_ports(spec).items()}
    pinout.update({f"ua[{k}]": pin
                   for k, pin in sorted(ua_pads(spec).items())})
    return pinout


def write_info_yaml(spec: dict, dest: Path, tiles: str | None = None) -> None:
    """The info.yaml at the workspace's harden/ root - precheck.py
    walks up from the GDS looking for exactly this file (main(): `while not
    os.path.exists(f"{yaml_dir}/info.yaml")`), and reads `top_module`/
    `tiles` from it - and, for an analog tile, `analog_pins` and each used
    ua[k]'s pinout line, which its analog pin check reads. It also carries
    what the release check holds the shipped file to (#508): clock_hz from
    the spec's clock, and a pinout line naming the spec port on every bit
    tt_pins uses."""
    import yaml
    ua = ua_pads(spec)
    project = {"title": info_title(spec), "top_module":
               wrapper_name(spec), "tiles": tiles or spec_tiles(spec),
               "clock_hz": info_clock_hz(spec)}
    if ua:
        project["analog_pins"] = len(ua)
    data = {"project": project, "pinout": info_pinout(spec)}
    dest.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def info_md(spec: dict) -> str:
    """docs/info.md for a tile with no hand-kept one (#508): what it does
    (the spec's requirements), its clock and pins, from the spec alone."""
    lines = [f"# {spec.get('top', '')}", "", "## How it works", ""]
    reqs = [r for r in spec.get("requirements") or []
            if isinstance(r, dict) and r.get("text")]
    if reqs:
        lines.append("The requirements chip-flow checked it against:")
        lines.append("")
        lines += [f"- {r.get('id', '')}: {' '.join(str(r['text']).split())}"
                  for r in reqs]
    else:
        lines.append(f"The {spec.get('top', '')} design.")
    hz = info_clock_hz(spec)
    domains = (spec.get("clock") or {}).get("domains") or ["the clock"]
    lines += ["", "## How to test", "",
              (f"Clock {', '.join(map(str, domains))} at {hz} Hz."
               if hz else "No clock."), "",
              "| pin | port |", "| --- | --- |"]
    lines += [f"| {key} | {name} |"
              for key, name in info_pinout(spec).items()]
    lines += ["", "## External hardware", "", "None.", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# precheck's own missing python dependency (VENDORED.md: "the one
# integration point, not a source edit")
# ---------------------------------------------------------------------------
def _pydeps_cache_root() -> Path:
    import os
    if os.environ.get("CC_WORKER_SANDBOX") == "1" or \
            os.environ.get("CC_MEMBER_SANDBOX") == "1":
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return base / "chip-flow" / "tt-precheck-pydeps"


def ensure_precheck_deps(eda_bin: Path) -> Path:
    """Return a directory holding `gdstk` (and anything else precheck.py
    imports that the image does not carry), installing it on first use with
    `eda python3 -m pip install --target` - never under
    ~/.cc/toolchains (CLAUDE.md: it is a read-only image; every write here
    goes to the same sandbox-aware cache root bin/eda's own shim cache
    uses, checked with realpath before anything is written to it)."""
    cache = _pydeps_cache_root()
    marker = cache / ".ok"
    real = Path(cache).resolve() if cache.exists() else cache
    if str(TT_DIR.resolve()) in str(real):
        raise TTError(f"refusing to write pydeps cache under vendored tt/: {real}")
    if marker.is_file():
        return cache
    cache.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [str(eda_bin), "python3", "-m", "pip", "install", "--no-input",
         "--target", str(cache), "gdstk"],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise TTError(f"could not install precheck's python deps into "
                      f"{cache}: {proc.stderr[-2000:]}")
    marker.write_text("ok\n", encoding="utf-8")
    return cache


def yowasp_yosys_shim_dir(eda_bin: Path, cache: Path) -> Path:
    """A directory holding a `yowasp-yosys` shim (VENDORED.md) that re-execs
    `eda_bin yosys` - written into the same cache ensure_precheck_deps()
    returns, so both live under one sandbox-aware, non-toolchain root."""
    shim_dir = cache / "bin"
    shim_dir.mkdir(parents=True, exist_ok=True)
    shim = shim_dir / "yowasp-yosys"
    import shlex
    body = f"#!/bin/sh\nexec {shlex.quote(str(eda_bin))} yosys \"$@\"\n"
    shim.write_text(body, encoding="utf-8")
    shim.chmod(0o755)
    return shim_dir
