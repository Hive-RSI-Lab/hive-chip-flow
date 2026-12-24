"""netlistlib.py - SPICE netlist device scanning for /ade (docs/design.md
1.5, "### M8."). New at M8: no /hwde precedent (hwde's netlists are derived
from a KiCad schematic, never hand/agent-written against a PDK). Backs
check_netlist_lint.py's static checks (known models, floating nodes) and
check_bench_strength.py's device-mutant generator (gates.yaml's own words:
"size doubled, connection removed, type flipped, bias halved").

Device line shape this module understands - every real gf180mcuD PDK
instantiation seen in this repo's own probes and in docs/spikes/dcosim's
netlists follows it: `x<ref> <node> [<node> ...] <model_or_subckt> [k=v
...]`. The model/subckt name is not at a fixed column (a call's node count
depends on the target `.subckt`'s own pin list), so it is found by scanning
back from the end of the line past every trailing `k=v` token - the first
bareword hit that way is the model name, everything between the ref and it
are nodes. Only `x...` lines are scanned; `.subckt`/`.ends`/`.model`/`.param`
and comment/control lines are not devices.
"""
from __future__ import annotations

import functools
import math
import re
from pathlib import Path

GLOBAL_NETS = {"0", "gnd", "vss"}
PDK_NGSPICE_FILES = ("sm141064.spice", "sm141064_mim.spice")
# Standard-cell subckts a mixed-signal macro may instantiate as drivers
# (msde's drivers-in-macro split). Optional: a PDK tree without them still
# lints primitives.
PDK_STDCELL_FILES = tuple(
    f"libs.ref/{lib}/spice/{lib}.spice"
    for lib in ("gf180mcu_fd_sc_mcu7t5v0", "gf180mcu_fd_sc_mcu9t5v0"))
SUBCKT_RE = re.compile(r"^\s*\.subckt\s+(\S+)((?:\s+\S+)*)", re.IGNORECASE)
DEVICE_RE = re.compile(r"^\s*[xX](\S+)\s+(.*)$")


def strip_comment(line: str) -> str:
    # SPICE line comments start with '*' at column 1 (a whole-line comment)
    # or '$' / ';' inline - only the whole-line form matters for our
    # device/subckt scans (every real deck here comments a full line, never
    # trails an inline '$').
    return "" if line.lstrip().startswith("*") else line


def join_continuations(netlist_text: str) -> list[str]:
    """netlist_text's lines with every SPICE `+` continuation line folded
    into the line before it. Comment and blank lines are dropped, so a `*`
    line between a header and its `+` lines does not break the join."""
    out: list[str] = []
    for raw in netlist_text.splitlines():
        line = strip_comment(raw)
        if not line.strip():
            continue
        if line.lstrip().startswith("+") and out:
            out[-1] += " " + line.lstrip()[1:].strip()
        else:
            out.append(line)
    return out


def known_models(pdk_root: Path) -> set[str]:
    """Every `.subckt NAME` the PDK's own ngspice model files and its
    standard-cell spice libraries declare - read live off this box's real
    PDK tree, never a hardcoded snapshot that could drift from whatever
    `EDA_TOOLCHAIN` actually points at."""
    names: set[str] = set()
    ngspice_dir = Path(pdk_root) / "libs.tech" / "ngspice"
    found_any = False
    for fname in PDK_NGSPICE_FILES:
        p = ngspice_dir / fname
        if not p.is_file():
            continue
        found_any = True
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            m = SUBCKT_RE.match(strip_comment(line))
            if m:
                names.add(m.group(1).lower())
    if not found_any:
        from checklib import CheckError
        raise CheckError(f"no PDK ngspice model files found under {ngspice_dir}")
    for rel in PDK_STDCELL_FILES:
        p = Path(pdk_root) / rel
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            m = SUBCKT_RE.match(line)
            if m:
                names.add(m.group(1).lower())
    return names


def parse_devices(netlist_text: str) -> list[dict]:
    """[{ref, nodes: [...], model, params: {k: v}, line}] for every `x...`
    instantiation line in netlist_text, in file order."""
    out = []
    for lineno, raw in enumerate(netlist_text.splitlines(), 1):
        line = strip_comment(raw)
        m = DEVICE_RE.match(line)
        if not m:
            continue
        ref = "x" + m.group(1)
        tokens = m.group(2).split()
        if not tokens:
            continue
        i = len(tokens) - 1
        while i > 0 and "=" in tokens[i]:
            i -= 1
        model = tokens[i]
        nodes = tokens[:i]
        params = {}
        for tok in tokens[i + 1:]:
            if "=" in tok:
                k, _, v = tok.partition("=")
                params[k.lower()] = v
        out.append({"ref": ref, "nodes": nodes, "model": model.lower(),
                   "params": params, "line": lineno})
    return out


# Every SPICE element letter, as the name bench_strength's coverage report
# uses for it. parse_devices() above only reads `x` lines; parse_elements()
# below reads every element line, so a device no mutation class covers is
# named in the report instead of silently left out of the tally.
ELEMENT_KINDS = {
    "x": "subckt_instance", "b": "behavioural_source", "e": "vcvs",
    "g": "vccs", "f": "cccs", "h": "ccvs", "r": "resistor",
    "c": "capacitor", "l": "inductor", "k": "coupling", "m": "mosfet",
    "d": "diode", "q": "bjt", "j": "jfet", "z": "mesfet", "v": "vsource",
    "i": "isource", "s": "switch", "w": "switch", "t": "tline",
    "o": "tline", "u": "tline", "y": "tline", "a": "xspice", "n": "osdi",
    "p": "tline"}


def parse_elements(netlist_text: str) -> list[dict]:
    """[{ref, kind, line}] for EVERY element line in netlist_text, in file
    order - `x` instances and every other element letter (ELEMENT_KINDS;
    an unknown letter reads as kind "unknown"). Dot-cards, comments, `+`
    continuations and anything between `.control` and `.endc` are not
    elements. `ref` lowercases only the element letter, as parse_devices
    does."""
    out = []
    in_control = False
    for lineno, raw in enumerate(netlist_text.splitlines(), 1):
        line = strip_comment(raw).strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith(".control"):
            in_control = True
            continue
        if low.startswith(".endc"):
            in_control = False
            continue
        if in_control or line[0] in ".+$;":
            continue
        tok = line.split()[0]
        ref = tok[0].lower() + tok[1:]
        out.append({"ref": ref,
                    "kind": ELEMENT_KINDS.get(ref[0], "unknown"),
                    "line": lineno})
    return out


BSOURCE_RE = re.compile(r"^\s*([bB]\S*)\s+(\S+)\s+(\S+)\s+([vViI])\s*=\s*(.*?)\s*$")


def _split_expression(rest: str) -> tuple[str, str, str, str] | None:
    """(open, expr, close, trailing) for a B source's right-hand side: a
    '...' or {...} expression, or one bare token followed only by k=v
    params. None when the expression's extent cannot be told for sure (a
    bare expression with spaces, an unclosed quote or brace)."""
    if rest.startswith("'"):
        end = rest.find("'", 1)
        if end < 0:
            return None
        return "'", rest[1:end], "'", rest[end + 1:].strip()
    if rest.startswith("{"):
        depth = 0
        for i, ch in enumerate(rest):
            depth += ch == "{"
            depth -= ch == "}"
            if depth == 0:
                return "{", rest[1:i], "}", rest[i + 1:].strip()
        return None
    parts = rest.split()
    if not parts or not all("=" in t for t in parts[1:]):
        return None
    return "", parts[0], "", " ".join(parts[1:])


def parse_bsources(netlist_text: str) -> dict[str, dict]:
    """{ref.lower(): {ref, p, n, quantity: v|i, open, expr, close,
    trailing, line, unmutable}} for every `b<ref> n+ n- v=EXPR` /
    `i=EXPR` behavioural source in netlist_text. `unmutable` is None when
    the line can be mutated soundly on its own, else the reason it
    cannot: the expression runs onto a `+` continuation line, or its
    extent cannot be told for sure."""
    lines = netlist_text.splitlines()
    out = {}
    for idx, raw in enumerate(lines):
        line = strip_comment(raw)
        if not line.strip() or line.lstrip()[0] not in "bB":
            continue
        ref0 = line.split()[0]
        ref = "b" + ref0[1:]
        nxt = next((ln for ln in lines[idx + 1:]
                    if strip_comment(ln).strip()), "")
        m = BSOURCE_RE.match(line)
        split = _split_expression(m.group(5)) if m else None
        entry = {"ref": ref, "line": idx + 1, "unmutable": None}
        if nxt.lstrip().startswith("+"):
            entry["unmutable"] = ("its expression continues onto a '+' "
                                  "line - join it onto one line")
        elif m is None:
            entry["unmutable"] = ("not the `b<ref> n+ n- v=EXPR` / "
                                  "`i=EXPR` form")
        elif split is None:
            entry["unmutable"] = ("the expression's extent is ambiguous - "
                                  "wrap it in '...' or {...}")
        else:
            entry.update(p=m.group(2), n=m.group(3),
                         quantity=m.group(4).lower(), open=split[0],
                         expr=split[1], close=split[2], trailing=split[3])
        out[ref.lower()] = entry
    return out


def unmutable_reason(element: dict, netlist_text: str) -> str:
    """Why device_mutants() generated nothing for this parse_elements()
    entry (a declared device it could not mutate)."""
    kind = element["kind"]
    if kind == "behavioural_source":
        src = parse_bsources(netlist_text).get(element["ref"].lower())
        if src and src["unmutable"]:
            return src["unmutable"]
    if kind == "subckt_instance":
        return ("no w/l or r_width/r_length, no nfet/pfet model to flip and "
                "fewer than two nodes to disconnect")
    return f"no mutation class covers a {kind} element"


def subckt_pins(netlist_text: str) -> dict[str, list[str]]:
    """{subckt_name.lower(): [pin, ...]} for every `.subckt NAME p1 p2 ...`
    THIS netlist file itself declares - used to exclude a subckt's own
    header pins from the floating-node scan (they are meant to connect once
    inside, many times outside)."""
    out = {}
    for line in join_continuations(netlist_text):
        m = SUBCKT_RE.match(line)
        if m:
            out[m.group(1).lower()] = m.group(2).split()
    return out


def floating_nodes(devices: list[dict], declared_pins: set[str]) -> list[str]:
    """Nodes touched by exactly one device terminal across the whole
    netlist - excluding GLOBAL_NETS (ground/supply rails, expected to fan
    out to zero or one terminal in a tiny corpus bench) and declared_pins
    (a subckt's own header pins, meant to connect externally)."""
    counts: dict[str, int] = {}
    for dev in devices:
        for n in dev["nodes"]:
            key = n.lower()
            if key in GLOBAL_NETS or key in declared_pins:
                continue
            counts[key] = counts.get(key, 0) + 1
    return sorted(n for n, c in counts.items() if c < 2)


# ------------------------------------------------------------- device mutants
# bench_strength (gates.yaml, "### M8."): "faults.py device mutants (size
# doubled, connection removed, type flipped, bias halved)". One mutant
# changes exactly ONE aspect of ONE declared device; every mutant must push
# at least one bench measure out of its bound (a survivor is the fault:
# "bounds wide enough to pass anything").

def _flip_target(model: str) -> str | None:
    """The opposite-type MOS model at the SAME voltage rating (a 3.3V nfet
    flips to the 3.3V pfet, never to a 6V device) - "type flipped" must stay
    a same-rail swap, or the mutant would also be a supply/model mismatch
    the netlist_lint gate would refuse before bench_strength ever ran it."""
    pairs = {"nfet_03v3": "pfet_03v3", "pfet_03v3": "nfet_03v3",
            "nfet_05v0": "pfet_05v0", "pfet_05v0": "nfet_05v0",
            "nfet_06v0": "pfet_06v0", "pfet_06v0": "nfet_06v0"}
    return pairs.get(model)


SOURCE_RE = re.compile(r"^\s*([iIvV])(\S+)\s+(\S+)\s+(\S+)\s+(?:dc\s+)?"
                       r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*$")


def parse_sources(bench_text: str) -> dict[str, dict]:
    """{ref.lower(): {ref, kind: i|v, p, n, value, line}} for every plain
    `i<ref>`/`v<ref> p n [dc] VALUE` bias source in a bench file - the
    reference/tail current or voltage a mirror-style bench declares, which
    lives in tb/, never in netlist/ (netlistlib.parse_devices only sees
    `x...` subcircuit instances)."""
    out = {}
    for lineno, raw in enumerate(bench_text.splitlines(), 1):
        m = SOURCE_RE.match(strip_comment(raw))
        if m:
            kind, ref, p, n, val = m.groups()
            out[(kind.lower() + ref).lower()] = {
                "ref": kind.lower() + ref, "kind": kind.lower(), "p": p,
                "n": n, "value": val, "line": lineno}
    return out


def device_mutants(netlist_text: str, device_refs: list[str],
                   bench_text: str | None = None, sizing: dict | None = None,
                   pdk_root: Path | None = None) -> list[dict]:
    """[{id, ref, kind, target: netlist|bench, describe, apply(text) ->
    text}] - one entry per (declared device ref, mutation kind) combination.
    `kind` is one of gates.yaml's four named classes for bench_strength:
    size_doubled/connection_removed (a device's own W or a terminal, from
    netlist_text's `x...` lines; a MOSFET `w` that would pass its model's
    largest PDK `wmax` once doubled is doubled as a second parallel device
    instead - wmax read from the PDK files bench_text includes under
    pdk_root, sizing resolving a named w), type_flipped (an nfet<->pfet swap at the
    same voltage rating, netlist_text), bias_halved (a plain `i`/`v` source
    declared in bench_text, e.g. a mirror's reference current). A
    behavioural `b...` source in netlist_text gets two: output_stuck (its
    expression replaced by 0) and gain_halved (its expression times 0.5,
    kept inside the line's own '...' or {...}); one parse_bsources() marks
    unmutable gets none. A capacitor - a PDK cap `x...` instance
    (cap_size_key) or a plain `c...` element (parse_capacitors) - gets
    cap_halved (its c_width, or its value, times 0.5) and cap_removed (its
    line commented out): a compensation cap's job is a phase margin, so a
    bench that cannot see it gone or halved is not a stability bench (issue
    #100). Any other declared ref gets none either - the caller names it
    (parse_elements, unmutable_reason)."""
    devices = {d["ref"]: d for d in parse_devices(netlist_text)}
    sources = parse_sources(bench_text) if bench_text else {}
    bsources = parse_bsources(netlist_text)
    caps = parse_capacitors(netlist_text)
    mutants: list[dict] = []
    for ref in device_refs:
        dev = devices.get(ref)
        if dev is not None and cap_size_key(dev) is not None:
            # a PDK capacitor (cap_mim_*, cap_nmos_*...): halved and removed
            # stand in for size_doubled and connection_removed - a 2-pin
            # cap with one pin floated IS a removed cap, said plainly
            mutants.append(_cap_halved_mutant(ref, dev, cap_size_key(dev)))
            mutants.append(_cap_removed_mutant(ref, dev["line"]))
            continue
        cap = caps.get(ref.lower())
        if cap is not None:
            mutants.append(_cap_halved_mutant(ref, cap, None))
            mutants.append(_cap_removed_mutant(ref, cap["line"]))
            continue
        if dev is not None:
            model = dev["model"]
            # a MOSFET's w/l, or a gf180mcu_fd_pr resistor's r_width/r_length
            w_key = next((k for k in ("w", "r_width") if k in dev["params"]), None)
            l_key = next((k for k in ("l", "r_length") if k in dev["params"]), None)
            if w_key or l_key:
                over = (_doubled_w_over_wmax(netlist_text, dev, bench_text,
                                             sizing, pdk_root)
                        if w_key == "w" else False)
                mutants.append(_parallel_w_mutant(ref, dev, netlist_text)
                               if over
                               else _size_mutant(ref, dev, w_key or l_key))
            if len(dev["nodes"]) >= 2:
                mutants.append(_disconnect_mutant(ref, dev))
            flip = _flip_target(model)
            if flip:
                mutants.append(_retype_mutant(ref, dev, flip))
            continue
        bsrc = bsources.get(ref.lower())
        if bsrc is not None:
            if bsrc["unmutable"] is None:
                mutants.append(_bstuck_mutant(ref, bsrc))
                mutants.append(_bgain_mutant(ref, bsrc))
            continue
        src = sources.get(ref.lower())
        if src is not None:
            mutants.append(_bias_mutant(ref, src))
    return mutants


CAP_RE = re.compile(r"^\s*([cC]\S*)\s+(\S+)\s+(\S+)\s+(\S+)(.*)$")


def cap_size_key(dev: dict) -> str | None:
    """The size param a PDK capacitor instance (model cap_*, GF180's
    c_width/c_length) is halved on, or None when dev is not one."""
    if not dev["model"].startswith("cap_"):
        return None
    return "c_width" if "c_width" in dev["params"] else None


def parse_capacitors(netlist_text: str) -> dict[str, dict]:
    """{ref.lower(): {ref, nodes, value, rest, line}} for every plain
    `c<ref> n1 n2 VALUE ...` element outside .control."""
    lines = netlist_text.splitlines()
    out = {}
    for el in parse_elements(netlist_text):
        if el["kind"] != "capacitor":
            continue
        m = CAP_RE.match(strip_comment(lines[el["line"] - 1]))
        if m:
            ref, n1, n2, val, rest = m.groups()
            out[ref.lower()] = {"ref": ref, "nodes": [n1, n2], "value": val,
                                "rest": rest.strip(), "line": el["line"]}
    return out


def _halved(value: str) -> str:
    num = spice_number(value)
    if num is not None:
        return repr(num * 0.5)
    else:
        # a brace expression or an SI-suffixed value: one expression, as
        # _size_mutant does, or ngspice drops a bare `*0.5`
        inner = value.strip()
        if inner.startswith("{") and inner.endswith("}"):
            inner = inner[1:-1]
        return "{(" + inner + ")*0.5}"


def _cap_halved_mutant(ref: str, dev: dict, key: str | None) -> dict:
    def apply(text: str) -> str:
        if key is None:  # a plain c element: its value
            tail = f" {dev['rest']}" if dev["rest"] else ""
            new_line = (f"{dev['ref']} {dev['nodes'][0]} {dev['nodes'][1]} "
                        f"{_halved(dev['value'])}{tail}")
        else:
            params = dict(dev["params"])
            params[key] = _halved(params[key])
            new_line = _rebuild_device_line(dev, dev["model"], dev["nodes"],
                                            params)
        return _replace_line(text, dev["line"], new_line)
    what = f"{key} halved" if key else "value halved"
    return {"id": f"{ref}_cap_halved", "ref": ref, "kind": "cap_halved",
            "target": "netlist", "describe": f"{ref}: capacitor {what}",
            "apply": apply}


def _cap_removed_mutant(ref: str, lineno: int) -> dict:
    def apply(text: str) -> str:
        return _replace_line(text, lineno,
                             f"* {ref} removed by bench_strength (cap_removed)")
    return {"id": f"{ref}_cap_removed", "ref": ref, "kind": "cap_removed",
            "target": "netlist", "describe": f"{ref}: capacitor removed",
            "apply": apply}


def _replace_line(text: str, lineno: int, new_line: str) -> str:
    lines = text.splitlines(keepends=True)
    ending = "\n" if lines[lineno - 1].endswith("\n") else ""
    lines[lineno - 1] = new_line + ending
    return "".join(lines)


def _rebuild_device_line(dev: dict, model: str, nodes: list[str],
                         params: dict[str, str]) -> str:
    parts = [dev["ref"], *nodes, model,
            *(f"{k}={v}" for k, v in params.items())]
    return " ".join(parts)


PDK_FILE_RE = re.compile(
    r"""^\s*\.(?:include|inc|lib)\s+['"]?\{\{PDK\}\}/([^'"\s]+)""",
    re.IGNORECASE)
MODEL_RE = re.compile(r"^\s*\.model\s+(\S+)", re.IGNORECASE)
WMAX_RE = re.compile(r"(?<![\w.])wmax\s*=\s*([^\s)]+)", re.IGNORECASE)


@functools.lru_cache(maxsize=None)
def _model_cards(path: Path) -> tuple[tuple[str, str], ...]:
    """((model name, the whole card as one line), ...) of one model file."""
    cards = []
    for line in join_continuations(
            path.read_text(encoding="utf-8", errors="replace")):
        m = MODEL_RE.match(line)
        if m:
            cards.append((m.group(1).lower(), line))
    return tuple(cards)


def model_wmax(bench_text: str, model: str, pdk_root: Path) -> float | None:
    """The largest wmax among `model`'s bins (`.model <model>` and
    `.model <model>.N`) in the PDK files bench_text includes as
    `{{PDK}}/...`. None when it cannot be read: no such file or card, or any
    one of those cards without a plain-number wmax."""
    paths = []
    for line in join_continuations(bench_text):
        m = PDK_FILE_RE.match(line)
        if m:
            path = Path(pdk_root) / m.group(1)
            if path not in paths:
                paths.append(path)
    name_re = re.compile(re.escape(model.lower()) + r"(?:\.\d+)?")
    values = []
    for path in paths:
        if not path.is_file():
            return None
        for name, card in _model_cards(path):
            if not name_re.fullmatch(name):
                continue
            m = WMAX_RE.search(card)
            value = spice_number(m.group(1)) if m else None
            if value is None:
                return None
            values.append(value)
    return max(values) if values else None


def _device_w(value: str, sizing: dict | None) -> float | None:
    """A device's w in metres: a SPICE number, or one name (bare, '...' or
    {...}) that sizing gives a number. None for anything else."""
    num = spice_number(value)
    if num is not None:
        return num
    name = value.strip().strip("'{}").strip().lower()
    for key, entry in (sizing or {}).items():
        if str(key).lower() == name:
            val = entry.get("value") if isinstance(entry, dict) else entry
            return None if val is None else spice_number(str(val))
    return None


def _continued(netlist_text: str, lineno: int) -> bool:
    """Whether line `lineno` carries on in a later `+` line."""
    for raw in netlist_text.splitlines()[lineno:]:
        line = strip_comment(raw).lstrip()
        if line:
            return line.startswith("+")
    return False


def _doubled_w_over_wmax(netlist_text: str, dev: dict, bench_text: str | None,
                         sizing: dict | None, pdk_root: Path | None) -> bool:
    """True only for a MOSFET whose doubled w is known to exceed its model's
    known wmax. Anything unread is False: the plain doubling stays, so a
    deck ngspice cannot load is an unkilled survivor, not a quiet pass."""
    if bench_text is None or pdk_root is None:
        return False
    if not dev["model"].startswith(("nfet_", "pfet_")):
        return False
    if _continued(netlist_text, dev["line"]):
        return False  # a copy of the first line alone would lose parameters
    w = _device_w(dev["params"]["w"], sizing)
    if w is None:
        return False
    wmax = model_wmax(bench_text, dev["model"], pdk_root)
    return wmax is not None and 2.0 * w > wmax


def _parallel_w_mutant(ref: str, dev: dict, netlist_text: str) -> dict:
    taken = {e["ref"].lower() for e in parse_elements(netlist_text)}
    copy_ref, n = f"{dev['ref']}_par", 1
    while copy_ref.lower() in taken:
        n += 1
        copy_ref = f"{dev['ref']}_par{n}"

    def apply(text: str) -> str:
        lines = text.splitlines(keepends=True)
        original = lines[dev["line"] - 1].rstrip("\r\n")
        copy = _rebuild_device_line(dict(dev, ref=copy_ref), dev["model"],
                                    dev["nodes"], dev["params"])
        return _replace_line(text, dev["line"], f"{original}\n{copy}")
    return {"id": f"{ref}_size_doubled_w", "ref": ref, "kind": "size_doubled",
            "target": "netlist",
            "describe": f"{ref}: w doubled as two parallel devices (2w over "
                        "the model's wmax)",
            "apply": apply}


def _size_mutant(ref: str, dev: dict, key: str) -> dict:
    def apply(text: str) -> str:
        params = dict(dev["params"])
        try:
            params[key] = repr(float(params[key]) * 2.0)
        except ValueError:
            # a brace expression or an SI-suffixed value ("4u"): ngspice
            # reads a bare `{w_out}*2` or `4u*2` as the value alone and drops
            # the `*2`, so the doubling must sit inside one expression
            inner = params[key].strip()
            if inner.startswith("{") and inner.endswith("}"):
                inner = inner[1:-1]
            params[key] = "{(" + inner + ")*2}"
        new_line = _rebuild_device_line(dev, dev["model"], dev["nodes"], params)
        return _replace_line(text, dev["line"], new_line)
    return {"id": f"{ref}_size_doubled_{key}", "ref": ref, "kind": "size_doubled",
           "target": "netlist", "describe": f"{ref}: {key} doubled",
           "apply": apply}


def _disconnect_target(dev: dict) -> tuple[int, str]:
    """(index, name) of the terminal a connection_removed mutant floats.
    Normally the last one (a MOSFET's bulk in d g s b order). When a
    4-terminal device's bulk is the same node as its own source (compared
    case-insensitively, as spice does), floating the bulk changes nothing a
    simulation can see, so the drain (first terminal) is floated instead - a
    stronger mutant, not an exclusion (owner ruling, 2026-09-25). The same
    rule covers a 3-terminal resistor (ppolyf_u's `r0 r1 body`): its body
    carries only parasitics, so its first terminal is floated instead."""
    nodes = dev["nodes"]
    if len(nodes) == 3 and ("r_width" in dev["params"]
                            or "r_length" in dev["params"]):
        return 0, "first terminal (a resistor's body carries only parasitics)"
    if len(nodes) == 4 and nodes[3].lower() == nodes[2].lower():
        return 0, "drain (bulk tied to its own source)"
    if len(nodes) == 4:
        return 3, "bulk"
    return len(nodes) - 1, "last terminal"


def _disconnect_mutant(ref: str, dev: dict) -> dict:
    idx, name = _disconnect_target(dev)

    def apply(text: str) -> str:
        nodes = list(dev["nodes"])
        nodes[idx] = f"__floating_{ref}__"
        new_line = _rebuild_device_line(dev, dev["model"], nodes, dev["params"])
        return _replace_line(text, dev["line"], new_line)
    return {"id": f"{ref}_connection_removed", "ref": ref,
           "kind": "connection_removed", "target": "netlist",
           "describe": f"{ref}: {name} disconnected", "apply": apply}


def _retype_mutant(ref: str, dev: dict, flip_model: str) -> dict:
    def apply(text: str) -> str:
        new_line = _rebuild_device_line(dev, flip_model, dev["nodes"], dev["params"])
        return _replace_line(text, dev["line"], new_line)
    return {"id": f"{ref}_type_flipped", "ref": ref, "kind": "type_flipped",
           "target": "netlist",
           "describe": f"{ref}: {dev['model']} -> {flip_model}", "apply": apply}


def _bias_mutant(ref: str, src: dict) -> dict:
    def apply(text: str) -> str:
        half = repr(float(src["value"]) / 2.0)
        new_line = f"{src['ref']} {src['p']} {src['n']} dc {half}"
        return _replace_line(text, src["line"], new_line)
    return {"id": f"{ref}_bias_halved", "ref": ref, "kind": "bias_halved",
           "target": "bench", "describe": f"{ref}: bias halved",
           "apply": apply}


def _bsource_line(src: dict, expr: str) -> str:
    rhs = f"{src['open']}{expr}{src['close']}"
    tail = f" {src['trailing']}" if src["trailing"] else ""
    return f"{src['ref']} {src['p']} {src['n']} {src['quantity']}={rhs}{tail}"


def _bstuck_mutant(ref: str, src: dict) -> dict:
    def apply(text: str) -> str:
        new_line = _bsource_line(dict(src, open="", close=""), "0")
        return _replace_line(text, src["line"], new_line)
    return {"id": f"{ref}_output_stuck", "ref": ref, "kind": "output_stuck",
            "target": "netlist",
            "describe": f"{ref}: output stuck at 0", "apply": apply}


def _bgain_mutant(ref: str, src: dict) -> dict:
    def apply(text: str) -> str:
        new_line = _bsource_line(src, f"({src['expr']})*0.5")
        return _replace_line(text, src["line"], new_line)
    return {"id": f"{ref}_gain_halved", "ref": ref, "kind": "gain_halved",
            "target": "netlist",
            "describe": f"{ref}: expression gain halved", "apply": apply}


# ------------------------------------------------ simulator tolerances
# What a deck tells ngspice about its own resolution, so a gate can refuse a
# threshold that sits inside it (check_bench_strength's absolute
# sensitivity floor). ngspice's own defaults stand when a deck sets none.

NGSPICE_TOLERANCES = {"reltol": 1e-3, "abstol": 1e-12, "vntol": 1e-6}
SPICE_SCALE = {"t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "mil": 25.4e-6,
               "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15,
               "a": 1e-18}
SPICE_NUMBER_RE = re.compile(
    r"^([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)(meg|mil|[tgkmunpfa])?[a-z]*$",
    re.IGNORECASE)
OPTIONS_RE = re.compile(r"^\s*\.?options?\s+(.*)$", re.IGNORECASE)
TRAN_RE = re.compile(r"^\s*\.?tran\s+(.*)$", re.IGNORECASE)


def spice_number(token: str) -> float | None:
    """A SPICE number with its scale suffix (`0.2n`, `20u`, `1meg`, `5e-7`),
    or None when the token is not one (an expression, a variable)."""
    m = SPICE_NUMBER_RE.match(token.strip())
    if not m:
        return None
    return float(m.group(1)) * SPICE_SCALE.get((m.group(2) or "").lower(), 1.0)


def _directive_args(text: str, pattern: re.Pattern) -> list[list[str]]:
    """The argument tokens of every line matching `pattern`, continuation
    lines joined and a trailing `;`/`$` comment dropped."""
    out = []
    for line in join_continuations(text):
        m = pattern.match(line)
        if not m:
            continue
        toks = []
        for tok in re.sub(r"\s*=\s*", "=", m.group(1)).split():
            if tok[0] in ";$":
                break
            toks.append(tok)
        out.append(toks)
    return out


def sim_tolerances(texts: list[str]) -> dict[str, float]:
    """{reltol, abstol, vntol} as the decks in `texts` leave them: the
    loosest (largest) value any `.options`/`option` line sets, ngspice's
    default otherwise. Raises ValueError for a value that is not a plain
    number, which no floor can be read from."""
    out = dict(NGSPICE_TOLERANCES)
    seen: dict[str, float] = {}
    for text in texts:
        for toks in _directive_args(text, OPTIONS_RE):
            for tok in toks:
                key, _, val = tok.partition("=")
                key = key.lower()
                if key not in out:
                    continue
                v = spice_number(val)
                if v is None:
                    raise ValueError(f"option {key}={val!r} is not a number")
                seen[key] = max(seen.get(key, v), v)
    out.update(seen)
    return out


def _tran_run(toks: list[str]) -> dict:
    """{tstep, tstart, tstop, tmax} of one tran line's arguments, `tmax`
    its own or ngspice's default min(tstep, (tstop - tstart) / 50). Raises
    ValueError for one that is not a plain number."""
    nums = []
    for tok in toks:
        if tok.lower() == "uic":
            break
        v = spice_number(tok)
        if v is None:
            raise ValueError(f"tran argument {tok!r} is not a number")
        nums.append(v)
    if len(nums) < 2:
        raise ValueError("a tran line needs tstep and tstop")
    tstep, tstop = nums[0], nums[1]
    tstart = nums[2] if len(nums) > 2 else 0.0
    return {"tstep": tstep, "tstart": tstart, "tstop": tstop,
            "tmax": nums[3] if len(nums) > 3
            else min(tstep, (tstop - tstart) / 50.0)}


def tran_max_steps(texts: list[str]) -> list[float]:
    """The effective max step of every `.tran`/control `tran` line in
    `texts`: its own tmax, else ngspice's default min(tstep,
    (tstop - tstart) / 50). Raises ValueError for a tstep/tstop/tstart/tmax
    that is not a plain number."""
    return [_tran_run(toks)["tmax"] for text in texts
            for toks in _directive_args(text, TRAN_RE)]


# A transient's max step against its fastest source edge (#105's comparator
# finding): ngspice's default step, min(tstep, span/50), stepped a 50 ps
# clock edge in 10 ps and put the comparator's tail-current peak 10% off;
# at a max step of edge/10 it was still 3.5% off, at edge/25 within 0.2% of
# Xyce. A bench must hold its max step to EDGE_STEPS steps per edge.
EDGE_STEPS = 25
# a source's argument list, in parentheses or bare to the line's end; an
# expression in braces or quotes is one argument
SOURCE_FN_RE = re.compile(
    r"\b(pulse|pwl)\b\s*(?:\(((?:\{+[^{}]*\}+|'[^']*'|[^(){}'])*)\)"
    r"|((?:\{+[^{}]*\}+|'[^']*'|[^(){}'])+)$)", re.IGNORECASE)
COMMENT_RE = re.compile(r"\s*;|\s\$\s")     # ngspice's end-of-line comments
SOURCE_ARG_RE = re.compile(r"\{+[^{}]*\}+|'[^']*'|[^\s,]+")
# a PWL that repeats (r=) or starts late (td=): its points are not the
# times its edges happen at
PWL_SHIFT_RE = re.compile(r"\b(r|td)\s*=", re.IGNORECASE)


def _source_edge_times(text: str, tstep: float = 0.0) -> list[dict]:
    """{dur, start, period} of every readable edge source_edges names.
    `start` is the first one's time and `period` how often it comes back
    (None: once). A start that cannot be read is None: the edge happens, at
    a time this text does not say. ngspice gives a PULSE with a zero rise
    the transient's `tstep` as its rise, so the fall comes that much later."""
    out = []
    for line in join_continuations(text):
        if line.lstrip()[:1].lower() not in ("v", "i"):
            continue
        line = COMMENT_RE.split(line)[0]
        for m in SOURCE_FN_RE.finditer(line):
            toks = SOURCE_ARG_RE.findall(m.group(2) or m.group(3) or "")
            if m.group(1).lower() == "pulse":
                own = []
                td, tr, tf, pw, per = (
                    [spice_number(t) for t in toks[2:7]] + [None] * 5)[:5]
                if len(toks) > 6 and per is None:
                    td = None           # it repeats, and not known how often
                if tr:
                    own.append({"dur": tr, "start": td, "period": per or None})
                if tf:
                    # no pw: ngspice holds the pulse to the end of the run
                    fall = (float("inf") if len(toks) < 6 else
                            None if None in (td, tr, pw) else
                            td + (tr or tstep) + pw)
                    own.append({"dur": tf, "start": fall,
                                "period": per or None})
                out += own
                continue
            shifted = PWL_SHIFT_RE.search(line[m.start():])
            pts = list(zip(toks[0::2], toks[1::2]))
            for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
                a, b = spice_number(t0), spice_number(t1)
                n0, n1 = spice_number(v0), spice_number(v1)
                same = (n0 == n1) if None not in (n0, n1) else v0 == v1
                if a is not None and b is not None and b > a and not same:
                    out.append({"dur": b - a, "start": None if shifted else a,
                                "period": None})
    return out


def source_edges(text: str) -> list[float]:
    """The rise and fall times of every independent source's PULSE (tr,
    tf) and the duration of every PWL segment that changes value, in
    `text`. A zero edge (ngspice then uses tstep) and an edge written as an
    expression or a parameter are left out: no number can be read."""
    return [e["dur"] for e in _source_edge_times(text)]


def _edge_in_window(edge: dict, lo: float, hi: float) -> bool:
    """Whether any occurrence of `edge` overlaps lo..hi (lo == hi: a
    point). One that only touches an end of the window does not."""
    start, dur, period = edge["start"], edge["dur"], edge["period"]
    if start is None:
        return True
    eps = 1e-6 * dur
    if period and lo > start + dur:
        start += max(0, math.floor((lo - start - dur) / period)) * period
        if start + dur <= lo + eps:
            start += period
    return start < hi - eps and start + dur > lo + eps


# Measures that read the waveform's own values over a stretch of the run, so
# a step that jumps an edge inside that stretch moves them. The comparator's
# bench at a step as long as its clock edge (50 ps): i(vsns) AVG 3% low, its
# INTEG 4% low, and the MAX 10% high at a fifth of the edge (docs/xsim.md).
WINDOW_MEASURES = frozenset({"max", "min", "pp", "max_at", "min_at", "avg",
                             "rms", "integ"})
POINT_MEASURES = frozenset({"find", "deriv", "derivative"})
TRAN_MEASURE_RE = re.compile(
    r"^\s*\.?meas(?:ure)?\s+tran\s+(\S+)\s+(\S+)(.*)$", re.IGNORECASE)
# .control functions that boil a whole vector down to one number
REDUCE_RE = re.compile(
    r"\b(vecmax|vecmin|maximum|minimum|mean|stddev|length)\s*\(", re.IGNORECASE)
# an analysis other than tran: what follows it in .control reads its vectors
OTHER_RUN_RE = re.compile(
    r"^\s*(?:setplot\s+)?(?:op|dc|ac|noise|disto|sp|pz|tf|sens|pss)(?:\d|\s|$)",
    re.IGNORECASE)
COMPARE = r"(?:\b(?:gt|ge|lt|le|eq|ne)\b|[<>]=?)"
# a name, with any loop variable inside it (`pk_$i`)
NAME = r"[A-Za-z_]\w*(?:\$&?\{?\w+\}?\w*)*"
NAME_RE = re.compile(rf"(?<![\w.]){NAME}")
LOOP_VAR_RE = re.compile(r"\$&?\{?(\w+)\}?")
# a line that gives a name its value: let/set, any .meas, an echoed result
NAME_SET_RE = re.compile(
    rf"^\s*(?:(let|set)\s+|\.?meas(?:ure)?\s+\w+\s+)({NAME})(.*)$",
    re.IGNORECASE)
ECHO_RE = re.compile(r"^\s*echo\b(.*)$", re.IGNORECASE)
ECHO_PAIR_RE = re.compile(rf"({NAME})\s*=\s*\$&?\{{?({NAME})")
BLOCK_RE = re.compile(r"^\s*(if|while|dowhile|foreach|repeat|end)\b(.*)$",
                      re.IGNORECASE)
PROBE_RE = re.compile(r"\b[vi]\s*\([^()]*\)", re.IGNORECASE)
# one element of a vector (`x[3]`; `x[1,9]` is a row or a stretch of it)
ELEMENT_RE = re.compile(r"(?:\b[vi]\s*\([^()]*\)|\b[A-Za-z_]\w*)\s*\[[^\],]*\]",
                        re.IGNORECASE)
BARE_NAME_RE = re.compile(r"(?<![\w.$&{])[A-Za-z_]\w*(?!\w*\s*\()")
WORDS = frozenset({"gt", "ge", "lt", "le", "eq", "ne", "and", "or", "not",
                   "pi", "e", "yes", "no", "true", "false", "kelvin",
                   "echarge", "boltz", "planck"})
# .control lines, and the deck's .csparam, that make a plain vector
MADE_RE = re.compile(r"^\s*(?:\.csparam|compose)\s+(\w+)", re.IGNORECASE)


def _loop_values(lines: list[str]) -> dict[str, list[str]]:
    """{variable: the values it takes} of every foreach in `lines` whose
    values are all written out."""
    out: dict[str, list[str]] = {}
    unread = set()
    for line in lines:
        m = re.match(r"^\s*foreach\s+(\w+)\s+(.*)$", line, re.IGNORECASE)
        if m:
            var, vals = m.group(1).lower(), COMMENT_RE.split(m.group(2))[0]
            out.setdefault(var, []).extend(vals.lower().split())
            if re.search(r"[$({`]", vals):
                unread.add(var)
    return {k: v for k, v in out.items() if k not in unread}


def _same_name(a: str, b: str, loops: dict[str, list[str]]) -> bool:
    """Whether two names can be the same one. A loop variable inside either
    (`pk_$i`) stands for each value its foreach gives it (`loops`), or for
    any text when that is not known."""
    def like(p: str, s: str) -> bool:
        out, at = "", 0
        for m in LOOP_VAR_RE.finditer(p):
            vals = loops.get(m.group(1))
            out += re.escape(p[at:m.start()]) + (
                (r"[\w$&{}]+" if "&" not in m.group() else   # $&k: a number
                 rf"(?:\d+|{LOOP_VAR_RE.pattern})") if vals is None else
                "(?:" + "|".join([*map(re.escape, vals),
                                  LOOP_VAR_RE.pattern]) + ")")
            at = m.end()
        return re.fullmatch(out + re.escape(p[at:]), s) is not None
    return a == b or ("$" in a and like(a, b)) or ("$" in b and like(b, a))


def _names_behind(lines: list[str], names: list[str]) -> set[str] | None:
    """`names` and every name their values are worked out from, followed
    back through `lines`' let/set/.meas/echo lines. One given a constant
    (`let ok = 1`) or counted up (`let n = n + 1`) rests on the if/while
    around it. A node inside v(...) or i(...) is not a name. None when one
    of `names` is given a value by no line this reads (a `print`): what is
    behind it is then unknown."""
    def used_in(text: str) -> set[str]:
        text = re.sub(r"\btran\d+\.", " ", PROBE_RE.sub(" ", text), flags=re.I)
        return {n.lower() for n in NAME_RE.findall(text)}

    loops = _loop_values(lines)
    sets: dict[str, set[str]] = {}
    blocks: list[set[str]] = []
    for line in lines:
        b, m, e = (r.match(line) for r in (BLOCK_RE, NAME_SET_RE, ECHO_RE))
        if b:
            word = b.group(1).lower()
            if word != "end":
                blocks.append(used_in(b.group(2))
                              if word in ("if", "while", "dowhile") else set())
            elif blocks:
                blocks.pop()
        elif m:
            used = used_in(m.group(3))
            n = m.group(2).lower()
            sets.setdefault(n, set()).update(
                used, *(() if used - WORDS - {n} else blocks))
        elif e:
            pairs = [(a.lower(), {c.lower()})
                     for a, c in ECHO_PAIR_RE.findall(e.group(1))]
            words = used_in(e.group(1))
            for n, used in pairs or [(n, words) for n in words]:
                sets.setdefault(n, set()).update(
                    used, *(() if used - WORDS - {n} else blocks))
    todo, seen = [n.lower() for n in names], set()
    if any(not any(_same_name(n, k, loops) for k in sets) for n in todo):
        return None
    while todo:
        n = todo.pop()
        if n not in seen:
            seen.add(n)
            for k, used in sets.items():
                if _same_name(n, k, loops):
                    todo += used
    return seen


def _drop_comparisons(expr: str) -> str:
    """`expr` without its comparisons (`v(q) gt 1`, `(time-4n) lt 0`): each
    is a 0/1 that says when, not how much."""
    out, group = [], ""
    stack: list[tuple[list[str], str]] = []
    # a name right before a parenthesis goes with it: `v(`, `abs(`
    for tok in re.findall(r"\w*\s*\(|\)|[^()\w]+|\w+", expr):
        if tok.endswith("("):
            stack.append((out, tok))
            out = []
        elif tok == ")" and stack:
            group = "".join(out)
            out, head = stack.pop()
            out.append(" " if re.search(COMPARE, group, re.I)
                       else f"{head}{group})")
        else:
            out.append(tok)
    text = "".join(out)
    return " " if re.search(COMPARE, text, re.I) else text


def _call_args(text: str) -> tuple[list[tuple[str, str]], str]:
    """([(function, argument)] of the REDUCE_RE calls in `text`, `text`
    with those calls taken out)."""
    calls, rest, at = [], "", 0
    while m := REDUCE_RE.search(text, at):
        depth, end = 1, m.end()
        while end < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[end], 0)
            end += 1
        calls.append((m.group(1).lower(), text[m.end():end - (not depth)]))
        rest, at = rest + text[at:m.start()] + " ", end
    return calls, rest + text[at:]


class _ControlVectors:
    """Which .control names hold a transient's waveform and which hold
    times, kept up to date let by let."""

    def __init__(self) -> None:
        self.set: set[str] = set()
        self.waves: set[str] = set()
        self.times = {"time"}

    def picks_time(self, expr: str) -> bool:
        """`expr` uses a time as a value (`outside*time`), not only as one
        side of a comparison (`v(q)*(time gt 6n)`)."""
        return re.search(rf"\b(?:{'|'.join(sorted(self.times))})\b",
                         _drop_comparisons(expr), re.I) is not None

    def is_wave(self, expr: str) -> bool:
        """`expr` is a waveform's own values, not a number and not only
        when a wave is past a level (`100*(v(q) gt 1)`)."""
        expr = _drop_comparisons(expr)
        expr = ELEMENT_RE.sub(" ", expr)
        if PROBE_RE.search(expr) or "@" in expr or "#branch" in expr.lower():
            return True
        # a name nothing here has set is a node's own vector
        return any(n in self.waves or n not in self.set | self.times | WORDS
                   for n in map(str.lower, BARE_NAME_RE.findall(expr)))

    def let(self, name: str, rest: str, in_tran: bool) -> None:
        name = name.lower()
        self.set.add(name)
        if rest.lstrip().startswith("["):
            return                      # one element: a number
        expr = _call_args(rest.partition("=")[2])[1]
        timed = in_tran and self.picks_time(expr)
        wave = in_tran and not timed and self.is_wave(expr)
        (self.times.add if timed else self.times.discard)(name)
        (self.waves.add if wave else self.waves.discard)(name)


def _wave_reads(lines: list[str]) -> list[dict]:
    """{name, kind, lo, hi, run} of every measure in `lines` that reads a
    waveform's own values over lo..hi of the transient `run` (_tran_run)."""
    trans = [(line, _tran_run(toks)) for line in lines
             for toks in _directive_args(line, TRAN_RE)]
    deck = next((r for line, r in reversed(trans)
                 if line.lstrip().startswith(".")), None)
    last = deck or (trans[0][1] if trans else None)
    run, vec, out = last, _ControlVectors(), []
    vec.set.update(m.group(1).lower() for m in map(MADE_RE.match, lines) if m)
    ran, looped = [], False             # the transients tran1, tran2, ... hold

    def add(name, kind, over, lo=None, hi=None):
        out.append({"name": name, "kind": kind.upper(), "run": over,
                    "lo": over["tstart"] if lo is None else lo,
                    "hi": over["tstop"] if hi is None else hi})

    for line in lines:
        dot = line.lstrip().startswith(".")
        m, n = TRAN_MEASURE_RE.match(line), NAME_SET_RE.match(line)
        if m:
            over = (deck if dot else None) or last
            name, kind = m.group(1), m.group(2).lower()
            tail = re.sub(r"\bwhen\s+time\s*=", "at=", m.group(3), flags=re.I)
            opts = dict(re.findall(r"\b(from|to|at)=(\S+)", re.sub(
                r"\s*=\s*", "=", tail.lower())))
            if over and kind in WINDOW_MEASURES:
                add(name, kind, over, *(spice_number(opts.get(k, ""))
                                        for k in ("from", "to")))
            elif over and kind in POINT_MEASURES:
                at = spice_number(opts.get("at", ""))
                if at is not None:      # else a crossing, or a loop's time
                    add(name, kind, over, at, at)
        if n:
            if (n.group(1) or "").lower() == "let":
                for kind, arg in _call_args(n.group(3))[0] if run else ():
                    if kind != "length" and vec.is_wave(arg) and not (
                            kind != "mean" and vec.picks_time(arg)):
                        add(n.group(2), kind, run)
                vec.let(n.group(2), n.group(3), run is not None)
            else:
                vec.set.add(n.group(2).lower())
        elif not dot and TRAN_RE.match(line):
            run = last = _tran_run(_directive_args(line, TRAN_RE)[0])
            ran.append(run)
        elif re.match(r"^\s*run\b", line, re.I):
            run = last = deck or last
            ran.append(run)
        elif plot := re.match(r"^\s*setplot\s+tran(\d*)", line, re.I):
            nth = int(plot.group(1) or 0)
            if 0 < nth <= len(ran) and not looped:
                last = ran[nth - 1]
            run = last
        elif OTHER_RUN_RE.match(line):
            run = None
        elif (b := BLOCK_RE.match(line)) and b.group(1).lower() != "end":
            looped = True               # plots can no longer be counted
    return out


def measures_across_coarse_edges(text: str, scored: list[str]) -> list[str]:
    """The measures behind the `scored` names that read a peak, an average,
    an integral or a point value during a source edge their transient's max
    step is too coarse for (shorter than EDGE_STEPS steps), each as `NAME
    KIND`. Empty when tran_step_coarse(text) is None.

    A FROM/TO that is missing or not a plain number runs to that end of the
    transient, and a vecmax, vecmin, maximum, minimum, mean or stddev of a
    waveform in .control has no window to read, so both count as covering
    every edge. A crossing (TRIG/TARG, WHEN, or a vecmax that picks a time
    out: `vecmax(outside*time)`) is never listed: whether the step moves it
    depends on how fast the measured wave crosses, which no deck text says.
    Nor is a point value at a time that is not a plain number. A measure in
    .control belongs to the last transient above it."""
    if not scored or tran_step_coarse(text) is None:
        return []
    lines = join_continuations(text)
    behind, loops = _names_behind(lines, scored), _loop_values(lines)
    out = []
    for read in _wave_reads(lines):
        name, run = read["name"], read["run"]
        if behind is not None and not any(
                _same_name(name.lower(), b, loops) for b in behind):
            continue
        label = f"{name} {read['kind']}"
        if label not in out and any(
                e["dur"] < EDGE_STEPS * run["tmax"] * (1 - 1e-9)
                and _edge_in_window(e, read["lo"], read["hi"])
                for e in _source_edge_times(text, run["tstep"])):
            out.append(label)
    return out


def tran_step_coarse(text: str) -> dict | None:
    """{tmax, edge, limit} when a bench's transient max step (tran_max_steps)
    is coarser than its fastest source edge / EDGE_STEPS, else None. A bench
    with no transient, no readable edge, or a tran line that is not plain
    numbers (a `$&` vector from .control) is not checked."""
    edges = source_edges(text)
    try:
        steps = tran_max_steps([text])
    except ValueError:
        return None
    if not edges or not steps:
        return None
    edge, tmax = min(edges), max(steps)
    limit = edge / EDGE_STEPS
    if tmax > limit * (1 + 1e-9):
        return {"tmax": tmax, "edge": edge, "limit": limit}
    return None