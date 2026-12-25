"""emwhole.py - the EM of a net judged on its drawing: every net magic's
extresist leaves whole, and the wires of those it splits.

emirlib reads a net's currents off the wire resistors extresist splits it
into. extresist leaves a net it finds short enough in one piece, with no
resistor, so nothing there names or bounds what that net carries, however
large. This module does, for check_analog_em_ir's rule `em_net_unsplit`:

1. `tap` puts a 0 V source in front of every device terminal on such a net
   in the netlist that is simulated. Its branch current is the current of
   that terminal, gate and junction charge included. One more source per
   net takes the parasitic capacitance magic hung on it. What these leave
   over is the net's pin.
2. A net whose whole current (the larger of what the terminals put in and
   what they take out) fits the DRC's narrowest wire and one cut passes on
   that alone (`plain_ratio`).
3. Any other is traced on the drawn GDS (`Tracer`): its diffusion, poly
   and metal polygons are joined by cut arrays, each MOS source or drain
   and each resistor head is put on its polygon, and two kinds of spot are
   held to em_limits.yaml. A cut array carries the sum of the terminals on
   one side of it, shared equally by its cuts. A straight line across a
   metal polygon, narrower than the net's whole current needs, carries the
   sum of the terminals and cuts on one side of the line.

The pin's current joins where the net's label is drawn, as it does in
extresist's network, so a spot is charged with the side the label is not on:
a contact on a dead end carries nothing. Where the current is not known it is
taken high, never low: a spot on a loop is charged with the net's whole
current; with no label, or one on each side, the larger side is taken; what
has no place of its own (a gate, bulk, diode, MIM plate or wire capacitance)
adds its size to every spot. A net over the plain bound that cannot be
traced, or a device on it that cannot be placed, is a finding, not a pass.
So is one whose name is also on metal not joined to it: magic makes one net
of the two, and what each piece carries is not known.

A net extresist does split has its wires held to their drawn width the same
way (rule `em_wire_over`, issue #780): the width magic writes on a segment of
its FastHenry file can be up to 5.8 times the metal drawn there, since it
joins pieces of different width into one segment. So `tap` puts a source on
every device terminal of these nets too, and a line across their metal is
judged as in 3. Their cut arrays are left to emirlib.assign_cuts, which
counts the cuts on the GDS but finds the arrays a net reaches by the
rectangles magic writes.

Not judged: current crowding inside poly, diffusion and the MIM plate (they
have no wire limit), the uneven share between the cuts of one array and in
the metal over it, and the IR drop of a whole supply net, which reads 0 V.
A net with no device on it, only pins, is not named.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

import emirlib
from emirlib import EmirError, base_net

SRC = "vemw"                 # the 0 V sources: vemw0, vemw1, ...
PIN = ("pin",)               # stands for the net's pin among device keys
MIM_TOP = (75, 0)            # FuseTop: a via4 on it lands on the MIM plate
_COMP, _RES = (22, 0), (110, 5)
_METALS = ["metal1", "metal2", "metal3", "metal4", "metal5"]
# magic's short layer names in a .nodes file, by what holds them here
_NODE_LAYERS = {**{f"{v}{t}": "sd" for v in ("", "mv")     # mv: 5 V and 6 V
                   for t in ("pdif", "ndif", "pdc", "ndc")},
                "p": "poly", "pc": "poly",
                **{f"m{i}": f"metal{i}" for i in range(1, 6)}}
_DEVICES = ("x", "m", "d", "q")     # cards whose last word is a model


# --- the netlist -------------------------------------------------------------

@dataclass
class Tap:
    net: str                 # base name of the net
    src: str                 # its 0 V source
    key: tuple | None        # the device, as the .ext writes it; None: loose
    split: bool = False      # extresist split the net into resistors


@dataclass
class Taps:
    taps: list = field(default_factory=list)

    def nets(self, split: bool = False) -> list:
        return sorted({t.net for t in self.taps if t.split == split})

    def currents(self, inst: str, branch_of, split: bool = False) -> dict:
        """{net: [(Tap, A)]}: what each terminal takes out of its net, of
        the nets extresist left whole or (`split`) of those it split.
        `branch_of(name)` is a source's branch current (a number or a
        series), or None: a terminal with no current is an error."""
        out = {}
        for t in self.taps:
            if t.split != split:
                continue
            i = branch_of(f"v.{inst}.{t.src}".lower())
            if i is None:
                raise EmirError(f"ngspice gave no current for {t.src}, a "
                                f"device terminal on net {t.net}")
            out.setdefault(t.net, []).append((t, i))
        return out


def _nm(um: float) -> int:
    return int(round(um * 1000))


def _device_key(model, gate, a, b, l_um, w_um):
    return (model.lower(), gate, frozenset((a, b)), _nm(l_um), _nm(w_um))


def _netlist_key(nodes, model, params, limits):
    """The key of a MOS or a poly/diffusion PDK resistor whose two ends are
    on different nets, else None (its terminals have no place)."""
    from netlistlib import spice_number

    def size(*names):
        return next((spice_number(params[k]) for k in names if k in params),
                    None)

    if emirlib.MOS_RE.search(model) and len(nodes) >= 4:
        a, gate, b = (base_net(n) for n in nodes[:3])
        ln, w = size("l"), size("w")
    elif (model in limits["resistors"] and len(nodes) >= 2
          and limits["resistors"][model]["head"] is not None):
        a, b, gate = base_net(nodes[0]), base_net(nodes[1]), None
        ln, w = size("r_length", "lr", "l"), size("r_width", "wr", "w")
    else:
        return None
    if a == b or not ln or not w:
        return None
    return _device_key(model, gate, a, b, ln * 1e6, w * 1e6)


def tap(pex_text: str, cell: str, resistors: list, limits: dict) -> tuple:
    """(netlist, Taps): `pex_text` with a 0 V source in front of every device
    terminal in `.subckt cell`. The source's + node is the net (or the
    piece of it a wire resistor of `resistors` splits off: `Tap.split`), so
    its branch current is what the terminal takes out of the net. The
    parasitic capacitors on one node sit behind one more source. A card of
    any other kind is an error: its current would go uncounted."""
    split = {base_net(n) for a, b, ohm in resistors if ohm > 0 for n in (a, b)}
    out, taps, inside, caps = [], Taps(), False, {}
    for line in emirlib._logical_lines(pex_text):
        tok = line.split()
        head = tok[0].lower() if tok else ""
        if head == ".subckt":
            inside = len(tok) > 1 and tok[1].lower() == cell.lower()
        elif head == ".ends":
            inside = False
        if inside and head[:1] == "c" and len(tok) >= 4:
            for j in (1, 2):
                node = tok[j].lower()
                net = base_net(node)
                if net == "0":
                    continue
                if node not in caps:
                    src = f"{SRC}{len(taps.taps)}"
                    caps[node] = f"{net}.w{len(taps.taps)}"
                    taps.taps.append(Tap(net, src, None, net in split))
                    out.append(f"{src} {tok[j]} {caps[node]} 0")
                tok[j] = caps[node]
            out.append(" ".join(tok))
            continue
        if inside and head[:1] not in (*_DEVICES, "c", "r", ".", "*", ""):
            raise EmirError(f"the extracted netlist of {cell} has the card "
                            f"{tok[0]}, whose current nothing here "
                            "counts")
        pos = [k for k, t in enumerate(tok) if k and "=" not in t]
        if not inside or head[:1] not in _DEVICES or len(pos) < 2:
            out.append(line)
            continue
        nodes = [tok[k].lower() for k in pos[:-1]]
        params = {k.lower(): v for k, v in
                  (t.split("=", 1) for t in tok[1:] if "=" in t)}
        key = _netlist_key(nodes, tok[pos[-1]].lower(), params, limits)
        ends = (() if key is None
                else (0, 2) if key[1] is not None else (0, 1))
        extra = []
        for j, node in enumerate(nodes):
            net = base_net(node)
            src = f"{SRC}{len(taps.taps)}"
            mine = f"{net}.w{len(taps.taps)}"
            extra.append(f"{src} {node} {mine} 0")
            tok[pos[j]] = mine
            taps.taps.append(Tap(net, src, key if j in ends else None,
                                 net in split))
        out += [" ".join(tok), *extra]
    return "\n".join(out) + "\n", taps


# --- currents ----------------------------------------------------------------

def stat(x, weights, limits) -> float:
    """The one current held to a DC limit: |x| of an operating point, or a
    transient's emirlib.pulsed_stat."""
    if weights is None:
        return abs(float(x))
    return float(emirlib.pulsed_stat(
        *(float(v) for v in emirlib.wave_stats(x, weights)), limits))


def whole_current(rows: list):
    """The current through the net: the larger of what its terminals put in
    and what they take out (its pin makes up the difference). A number, or a
    series taken at each timepoint."""
    import numpy as np

    a = np.array([np.asarray(i, dtype=float) for _t, i in rows])
    return np.maximum(np.maximum(a, 0).sum(axis=0),
                      np.maximum(-a, 0).sum(axis=0))


def plain_wire_ratio(i: float, limits: dict) -> float:
    """Use of the narrowest wire the DRC lets any metal layer have."""
    metals = [r for r in limits["layers"].values() if r["metal"]]
    return i / (min(r["min_width"] for r in metals) * 1e-6 * min(
        r["limit"] for r in metals))


def plain_ratio(i: float, limits: dict) -> float:
    """Use of the tightest limit there is: the narrowest wire the DRC lets
    any metal layer have, or one cut."""
    return max(plain_wire_ratio(i, limits),
               i / min(c["limit"] for c in limits["cuts"].values()))


def device_keys(rows: list) -> dict:
    """{device key: its terminals on the net}, what Tracer.spots takes."""
    keys: dict = {}
    for t, _i in rows:
        if t.key is not None:
            keys[t.key] = keys.get(t.key, 0) + 1
    return keys


# --- the drawn net -----------------------------------------------------------

@dataclass
class Spot:
    """One place current must pass: a cut array or a line across a metal
    polygon. `sides`: per side of it, how many of each device key's
    terminals the current of that side comes from, and PIN where the net's
    label is; None on a loop."""
    layer: str
    box: tuple               # um
    limit: float             # A, for the whole spot
    sides: list | None
    cuts: int | None = None
    width_um: float | None = None


def _ext_devices(ext_text: str) -> dict:
    """{device key: [(x, y) um]} of every MOS and resistor of a .ext."""
    sc = re.search(r"^scale\s+\S+\s+\S+\s+(\S+)", ext_text, re.M)
    unit = float(sc.group(1)) * 0.01 if sc else 0.01
    out = {}
    for m in re.finditer(r"^device\s+([mr])subckt\s+(\S+)\s+(-?\d+)\s+(-?\d+)"
                         r"\s+-?\d+\s+-?\d+\s+(.*)$", ext_text, re.M):
        kind, model, x, y, rest = m.groups()
        ln = re.search(r"\bl=(\d+)", rest)
        w = re.search(r"\bw=(\d+)", rest)
        names = [n.lower() for n in re.findall(r'"([^"]*)"', rest)]
        if not (ln and w) or len(names) < (4 if kind == "m" else 3):
            continue
        key = _device_key(model, names[1] if kind == "m" else None,
                          names[-2], names[-1], int(ln.group(1)) * unit,
                          int(w.group(1)) * unit)
        out.setdefault(key, []).append((int(x) * unit, int(y) * unit))
    return out


class Tracer:
    """The connectivity of one drawn top cell, read once for all its nets."""

    def __init__(self, gds_path, topcell, ext_text, nodes_text, limits):
        import klayout.db as kdb
        import layoutlib

        self.kdb, self.limits = kdb, limits
        self.layout = kdb.Layout()
        self.layout.read(str(gds_path))
        top = self.layout.cell(topcell)
        if top is None:
            raise EmirError(f"{gds_path} has no cell {topcell}")
        self.dbu = self.layout.dbu
        self.l2n = l2n = kdb.LayoutToNetlist(
            kdb.RecursiveShapeIterator(self.layout, top, []))

        def layer(name, gds):
            return l2n.make_layer(self.layout.layer(*gds), name)

        raw = {n: layer(n, g) for n, g in layoutlib._NET_STACK}
        comp, res = layer("comp", _COMP), layer("res", _RES)
        mim = layer("mim", MIM_TOP)
        self.gates = (raw["poly2"] & comp).merged()
        self.bodies = ((raw["poly2"] + comp) & res).merged()
        self.regions = {"sd": comp - raw["poly2"] - res,
                        "poly": raw["poly2"] - res, "mim": mim,
                        **{m: raw[m] for m in _METALS}}
        # cut layer: (its cuts, the region under it, over it, limit name)
        self.cuts = {
            "contact_comp": (raw["contact"] & self.regions["sd"], "sd",
                             "metal1", "contact_comp"),
            "contact_poly": (raw["contact"] & self.regions["poly"], "poly",
                             "metal1", "contact_poly"),
            "via1": (raw["via1"], "metal1", "metal2", "via1"),
            "via2": (raw["via2"], "metal2", "metal3", "via2"),
            "via3": (raw["via3"], "metal3", "metal4", "via3"),
            "via4": (raw["via4"] - mim, "metal4", "metal5", "via4"),
            "via4_mim": (raw["via4"] & mim, "mim", "metal5", "via4")}
        for name in ("sd", "poly"):
            l2n.register(self.regions[name], name)
        for name in ("contact_comp", "contact_poly", "via4", "via4_mim"):
            l2n.register(self.cuts[name][0], f"cut_{name}")
        for r in self.regions.values():
            l2n.connect(r)
        for cut, lo, hi, _ in self.cuts.values():
            l2n.connect(cut)
            l2n.connect(cut, self.regions[lo])
            l2n.connect(cut, self.regions[hi])
        l2n.extract_netlist()
        self.labels = {}              # net -> [(metal, Point)]
        for metal, gds in layoutlib._NET_LABELS.items():
            it = top.begin_shapes_rec(self.layout.layer(*gds))
            while not it.at_end():
                if it.shape().is_text():
                    t = it.shape().text.transformed(it.trans())
                    self.labels.setdefault(t.string.lower(), []).append(
                        (metal, kdb.Point(t.x, t.y)))
                it.next()
        self.ext = _ext_devices(ext_text)
        self.nodes = {}
        sc = re.search(r"^scale\s+\S+\s+\S+\s+(\S+)", ext_text, re.M)
        unit = float(sc.group(1)) * 0.01 if sc else 0.01
        for ln in nodes_text.splitlines():
            p = ln.split()
            if len(p) >= 4:
                self.nodes[p[0].lower()] = (float(p[1]) * unit,
                                            float(p[2]) * unit, p[3])

    # -- finding things on the drawing

    def _net(self, name):
        x, y, lay = self.nodes.get(name, (0, 0, None))
        region = self.regions.get(_NODE_LAYERS.get(lay))
        if region is None:
            raise EmirError(f"magic's .nodes file gives no place on a wire "
                            f"for net {name}")
        for dx, dy in ((.01, .01), (-.01, -.01), (.01, -.01), (-.01, .01)):
            net = self.l2n.probe_net(region, self.kdb.DPoint(x + dx, y + dy))
            if net is not None:
                return net
        raise EmirError(f"nothing is drawn at ({x:g}, {y:g}) on {lay}, where "
                        f"magic puts net {name}")

    def _place(self, key, xy, polys, name):
        """The node (layer, index) of `polys` the device's terminal is on."""
        kdb = self.kdb
        layer = "sd" if key[1] is not None else None
        pt = kdb.Point(round((xy[0] + .01) / self.dbu),
                       round((xy[1] + .01) / self.dbu))
        spot = kdb.Region(kdb.Box(pt.x - 1, pt.y - 1, pt.x + 1, pt.y + 1))
        body = (self.gates if layer else self.bodies).interacting(spot)
        hit = [(la, k) for la in ((layer,) if layer else ("poly", "sd"))
               for k, p in enumerate(polys.get(la, []))
               if not body.interacting(kdb.Region(p)).is_empty()]
        if body.count() != 1 or len(hit) != 1:
            raise EmirError(f"{key[0]} at ({xy[0]:g}, {xy[1]:g}) um touches "
                            f"{len(hit)} pieces of net {name}, not one")
        return hit[0]

    def spots(self, name: str, keys, i_total: float) -> list:
        """[Spot] of net `name`: every cut array, and every line across its
        metal narrower than `i_total` (A) needs. `keys`: {device key: how
        many devices of the netlist have it on this net}."""
        kdb = self.kdb
        net = self._net(name)
        for m, pt in self.labels.get(name, ()):
            at = kdb.DPoint(pt.x * self.dbu, pt.y * self.dbu)
            other = self.l2n.probe_net(self.regions[m], at)
            if other is not None and other.cluster_id != net.cluster_id:
                raise EmirError(
                    f"the name {name} is also on {m} at ({at.x:g}, {at.y:g}) "
                    f"um that is not joined to the rest of the net")
        polys = {}
        for la, r in self.regions.items():
            got = self.l2n.shapes_of_net(net, r, True).merged()
            if not got.is_empty():
                polys[la] = list(got.each())
        on = {}                       # node -> {key: terminals on it}
        for key, n in keys.items():
            places = self.ext.get(key, [])
            if len(places) != n:
                raise EmirError(f"the netlist has {n} {key[0]} of one size "
                                f"on net {name} and its .ext {len(places)}")
            for xy in places:
                node = self._place(key, xy, polys, name)
                row = on.setdefault(node, {})
                row[key] = row.get(key, 0) + 1
        pins = {}                     # node -> [Point] of the net's labels
        for m, pt in self.labels.get(name, ()):
            for k, p in enumerate(polys.get(m, [])):
                if p.inside(pt):
                    pins.setdefault((m, k), []).append(pt)
                    on.setdefault((m, k), {})[PIN] = 1
        edges = []                    # (cut layer, node, node, [Box])
        for cname, (cut, lo, hi, _lim) in self.cuts.items():
            mine = self.l2n.shapes_of_net(net, cut, True).merged()
            if mine.is_empty():
                continue
            gap = int(emirlib.CUT_GAP_UM / 2 / self.dbu)
            for group in mine.sized(gap).merged().each():
                pairs = {}
                for c in mine.interacting(kdb.Region(group)).each():
                    b = c.bbox()
                    ends = tuple(self._under(polys, la, b, name, cname)
                                 for la in (lo, hi))
                    pairs.setdefault(ends, []).append(b)
                edges += [(cname, u, v, bs) for (u, v), bs in pairs.items()]
        graph = _Graph(edges, on)
        out = []
        for k, (cname, u, v, boxes) in enumerate(edges):
            one = self.limits["cut_names"][self.cuts[cname][3]]["limit"]
            out.append(Spot(cname, self._um(boxes), one * len(boxes),
                            graph.across_edge(k), cuts=len(boxes)))
        for m in _METALS:
            for j, p in enumerate(polys.get(m, [])):
                out += self._lines(m, (m, j), p, edges, graph, i_total,
                                   pins.get((m, j), []))
        return out

    def _under(self, polys, layer, box, name, cname):
        c = box.center()
        for k, p in enumerate(polys.get(layer, [])):
            if p.bbox().contains(c) and p.inside(c):
                return (layer, k)
        raise EmirError(f"a {cname} cut of net {name} at ({c.x * self.dbu:g}, "
                        f"{c.y * self.dbu:g}) um is not on its {layer}")

    def _um(self, boxes):
        d = self.dbu
        return tuple(round(v * d, 3) for v in (
            min(b.left for b in boxes), min(b.bottom for b in boxes),
            max(b.right for b in boxes), max(b.top for b in boxes)))

    # -- lines across a metal polygon

    def _lines(self, layer, node, poly, edges, graph, i_total, pins):
        kdb = self.kdb
        limit = self.limits["layers"][layer]["limit"]        # A/m
        need = math.ceil(i_total / limit * 1e6 / self.dbu - 1e-6)
        region = kdb.Region(poly)
        bad = region.width_check(need, False, kdb.Region.Euclidian)
        if bad.count() == 0:
            return []

        def spot(box, width, sides):
            um = width * self.dbu
            return Spot(layer, self._um([box]), limit * um * 1e-6, sides,
                        width_um=round(um, 4))

        if not region.is_box() and not poly.is_rectilinear():
            # no straight line across a slanted wire is square to it
            worst = min(bad.each(), key=lambda e: e.distance())
            return [spot(worst.bbox(), worst.distance(), None)]
        mine = [(k, e[3]) for k, e in enumerate(edges) if node in e[1:3]]
        centres = [b.center() for _k, bs in mine for b in bs]
        out = []
        for line, box, width in _narrow_lines(kdb, poly, centres + pins,
                                              need):
            parts = kdb.Region(poly) - kdb.Region(line)
            parts.min_coherence = True
            parts = list(parts.merged().each())
            sides = None
            if len(parts) > 1:
                sides = graph.across_line(node, parts, mine, pins)
            out.append(spot(box, width, sides))
        return out


def _narrow_lines(kdb, poly, centres, need):
    """(cutting polygon, its Box, width) of each straight line across a
    rectilinear polygon shorter than `need` (all dbu): upright and level
    ones between any two neighbouring corners, cuts or labels, and the
    slanted one between two inside corners (the neck where two shapes meet
    at a corner)."""
    es = list(poly.each_edge())
    pts = [e.p1 for e in es]
    for upright in (True, False):
        def at(p):
            return p.x if upright else p.y

        def off(p):
            return p.y if upright else p.x
        flat = [(min(at(e.p1), at(e.p2)), max(at(e.p1), at(e.p2)), off(e.p1))
                for e in es if off(e.p1) == off(e.p2)]
        stops = sorted({at(p) for p in pts} | {at(c) for c in centres})
        for s0, s1 in zip(stops, stops[1:]):
            if s1 - s0 < 2:
                continue
            c = (s0 + s1) // 2
            ends = sorted(o for lo, hi, o in flat if lo <= c < hi)
            for a, b in zip(ends[::2], ends[1::2]):
                if b - a < need:
                    box = (kdb.Box(c, a, c + 1, b) if upright
                           else kdb.Box(a, c, b, c + 1))
                    yield kdb.Polygon(box), box, b - a
    inner = sorted((p for p in pts if sum(
        poly.inside(kdb.Point(p.x + dx, p.y + dy))
        for dx in (-1, 1) for dy in (-1, 1)) == 3), key=lambda p: p.x)
    for k, p in enumerate(inner):
        for q in inner[k + 1:]:
            if q.x - p.x >= need:
                break
            width = math.hypot(q.x - p.x, q.y - p.y)
            if q.x == p.x or q.y == p.y or width >= need or not all(
                    poly.inside(kdb.Point(round(p.x + (q.x - p.x) * f),
                                          round(p.y + (q.y - p.y) * f)))
                    for f in (.25, .5, .75)):
                continue
            yield (kdb.Path([p, q], 2, 2, 2).polygon(), kdb.Box(p, q), width)


class _Graph:
    """The net's polygons (nodes) joined by its cut arrays (edges)."""

    def __init__(self, edges, on):
        self.edges, self.on = edges, on
        self.at = {}
        for k, (_c, u, v, _b) in enumerate(edges):
            self.at.setdefault(u, []).append((k, v))
            self.at.setdefault(v, []).append((k, u))

    def _reach(self, start, no_edge=None, no_node=None):
        seen, todo = {start}, [start]
        while todo:
            for k, n in self.at.get(todo.pop(), ()):
                if k != no_edge and n != no_node and n not in seen:
                    seen.add(n)
                    todo.append(n)
        return seen

    def _sum(self, nodes):
        out = {}
        for n in nodes:
            for key, c in self.on.get(n, {}).items():
                out[key] = out.get(key, 0) + c
        return out

    def across_edge(self, k):
        _c, u, v, _b = self.edges[k]
        a = self._reach(u, no_edge=k)
        if v in a:
            return None
        return [self._sum(a), self._sum(self._reach(v, no_edge=k))]

    def across_line(self, node, parts, mine, pins=()):
        """What comes from each of the `parts` a line cuts polygon `node`
        into. What hangs on the polygon by one cut array gives each part
        its share of the cuts; by several, they must all be on one part,
        or it carries current round the line (None). `pins`: the net's
        labels on this polygon; one the line runs through is on every part."""
        where = {}                    # edge -> [cuts on each part]
        for k, boxes in mine:
            row = [0] * len(parts)
            for b in boxes:
                hit = [j for j, p in enumerate(parts) if p.inside(b.center())]
                if not hit:
                    return None
                row[hit[0]] += 1
            where[k] = row
        out, done = [{} for _ in parts], set()
        for pt in pins:
            hit = [j for j, p in enumerate(parts) if p.inside(pt)]
            for j in hit if len(hit) == 1 else range(len(parts)):
                out[j][PIN] = 1
        for k, _boxes in mine:
            if k in done:
                continue
            _c, u, v, _b = self.edges[k]
            beyond = self._reach(v if u == node else u, no_node=node)
            hang = [e for e, _bs in mine if set(self.edges[e][1:3]) & beyond]
            done |= set(hang)
            rows = [where[e] for e in hang]
            if len(hang) > 1 and sum(any(c) for c in zip(*rows)) > 1:
                return None
            total = [sum(r[j] for r in rows) for j in range(len(parts))]
            n = sum(total)
            for key, c in self._sum(beyond).items():
                for j, t in enumerate(total):
                    if t:
                        out[j][key] = out[j].get(key, 0) + c * t / n
        return out


# --- judging -----------------------------------------------------------------

def judge(rows: list, spots: list, weights, limits: dict) -> list:
    """[(ratio, A, Spot)] of a net's spots, worst first, from the currents
    `rows` ([(Tap, A)]) of its terminals."""
    import numpy as np

    whole = stat(whole_current(rows), weights, limits)
    by_key, loose = {}, 0.0
    for t, i in rows:
        if t.key is None:
            loose = loose + np.abs(np.asarray(i, dtype=float))
        else:
            by_key.setdefault(t.key, []).append(np.asarray(i, dtype=float))
    # Devices of one key (same nets, same size) cannot be told apart: each
    # place gets the largest current of them, and what that can be wrong by
    # is added to every spot.
    each = {}
    for key, xs in by_key.items():
        a = np.array(xs)
        each[key] = np.take_along_axis(
            a, np.abs(a).argmax(axis=0)[None, ...], axis=0)[0]
        loose = loose + (a.max(axis=0) - a.min(axis=0)) * len(xs)
    slack = stat(loose, weights, limits)
    out = []
    for s in spots:
        i = whole
        if s.sides is not None:
            # what comes from the side without the pin is all that crosses
            free = [side for side in s.sides if PIN not in side]
            sides = free if free and len(s.sides) == 2 else s.sides
            i = min(whole, slack + max(
                stat(sum((each[k] * c for k, c in side.items() if k != PIN),
                         0.0 * loose), weights, limits) for side in sides))
        out.append((i / s.limit, i, s))
    return sorted(out, key=lambda r: -r[0])
