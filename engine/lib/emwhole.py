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
joins pieces of different width into one segment. The wire resistors give
what goes in at each extracted node (emirlib.injections), capacitance
included, and the .res.ext where the node is, so these nets need no source:
`node_rows` lists their nodes and a line across their metal is charged as in
3. A node on more than one layer of its net that the line parts, or on none,
adds its size. A cut array or node the line itself touches may be on either
side of it: half its current goes to each and half its size is added. The
pin's current is what all the others leave over. A device terminal off the
drawing is a bulk, which magic places at the device: it is left out with its
resistors (wells, not wire), so its current goes in where they meet the drawn
net. The cut arrays of such a net are left to emirlib.assign_cuts, which
charges the cuts this module finds drawn on the net (Tracer.drawn_cuts) with
what the nodes near them carry. That can be too much or too little, so each
is judged here too (`bounds`): one the node charge puts over its limit is
held to the most it can carry, and one it charges with less than must cross
it is held to that. Must cross is only what the drawing settles: the array is
the one join of its two sides, the pin is on one of them, and what is not
placed is taken off. One with no extracted node near it is judged here alone.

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
AT = "at"                    # (AT, node): the key of an extracted node
MIM_TOP = (75, 0)            # FuseTop: a via4 on it lands on the MIM plate
_COMP, _RES = (22, 0), (110, 5)
_METALS = ["metal1", "metal2", "metal3", "metal4", "metal5"]
# magic's short layer names in a .nodes file, by what holds them here
_NODE_LAYERS = {**{f"{v}{t}": "sd" for v in ("", "mv")     # mv: 5 V and 6 V
                   for t in ("pdif", "ndif", "pdc", "ndc")},
                "p": "poly", "pc": "poly",
                **{f"m{i}": f"metal{i}" for i in range(1, 6)}}
# where Tracer.drawn_cuts may look a name up besides: the taps. A net is not
# traced from one: magic joins taps through the well, with no wire between
_TAP_LAYERS = {f"{v}{t}": "sd" for v in ("", "mv")
               for t in ("psd", "nsd", "psc", "nsc")}
_DEVICES = ("x", "m", "d", "q")     # cards whose last word is a model


# --- the netlist -------------------------------------------------------------

@dataclass
class Tap:
    net: str                 # base name of the whole net
    src: str                 # its 0 V source
    key: tuple | None        # the device, as the .ext writes it; None: loose


@dataclass
class Taps:
    taps: list = field(default_factory=list)

    def nets(self) -> list:
        return sorted({t.net for t in self.taps})

    def currents(self, inst: str, branch_of) -> dict:
        """{net: [(Tap, A)]}: what each terminal takes out of its net.
        `branch_of(name)` is a source's branch current (a number or a
        series), or None: a terminal with no current is an error."""
        out = {}
        for t in self.taps:
            i = branch_of(f"v.{inst}.{t.src}".lower())
            if i is None:
                raise EmirError(f"ngspice gave no current for {t.src}, a "
                                f"device terminal on unsplit net {t.net}")
            out.setdefault(t.net, []).append((t, i))
        return out


def cut_gds(name: str) -> tuple:
    """The GDS layer of a Tracer cut layer (`contact_sd`, `via1`)."""
    import layoutlib

    return tuple(dict(layoutlib._NET_STACK)[name.split("_")[0]])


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
    terminal in `.subckt cell` that is on a net none of the wire `resistors`
    is on. The source's + node is the net, so its branch
    current is what the terminal takes out of the net. The parasitic
    capacitors on such a net sit behind one more source. A card of any
    other kind is an error: its current would go uncounted."""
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
                net = base_net(tok[j].lower())
                if net in split or net == "0":
                    continue
                if net not in caps:
                    src = f"{SRC}{len(taps.taps)}"
                    caps[net] = f"{net}.w{len(taps.taps)}"
                    taps.taps.append(Tap(net, src, None))
                    out.append(f"{src} {tok[j]} {caps[net]} 0")
                tok[j] = caps[net]
            out.append(" ".join(tok))
            continue
        if inside and head[:1] not in (*_DEVICES, "c", "r", ".", "*", ""):
            raise EmirError(f"the extracted netlist of {cell} has the card "
                            f"{tok[0]}, whose current on an unsplit net "
                            "nothing here counts")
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
            if net in split:
                continue
            src = f"{SRC}{len(taps.taps)}"
            mine = f"{net}.w{len(taps.taps)}"
            extra.append(f"{src} {node} {mine} 0")
            tok[pos[j]] = mine
            taps.taps.append(Tap(net, src, key if j in ends else None))
        out += [" ".join(tok), *extra]
    return "\n".join(out) + "\n", taps


# --- currents ----------------------------------------------------------------

def stat(x, weights, limits) -> float:
    """The one current held to a DC limit: |x| of an operating point, or a
    transient's emirlib.pulsed_stat."""
    return one(three(x, weights), weights, limits)


def three(x, weights) -> tuple:
    """(mean |x|, rms, peak |x|) of a transient, |x| three times of an
    operating point."""
    if weights is None:
        return (abs(float(x)),) * 3
    return tuple(float(v) for v in emirlib.wave_stats(x, weights))


def one(stats, weights, limits) -> float:
    """The one current `stats` (three) is held to a DC limit by."""
    return (stats[0] if weights is None
            else float(emirlib.pulsed_stat(*stats, limits)))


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


def _is_terminal(node: str) -> bool:
    """`vss.t21` is a device's terminal, `vss.n3` a point of the wire."""
    return node[len(base_net(node)):].startswith(".t")


def node_rows(name: str, resistors: list, volts: dict, places=None) -> list:
    """[(Tap, A)] of a net extresist split: what each extracted node takes
    out of the wires (emirlib.injections). The net's own node is its pin and
    is left out as a pin is. With `places` (Tracer.node_places) a terminal
    off the net's drawing, as a bulk can be, is left out with its
    resistors: they are wells and no wire, so what they carry goes in where
    they meet the drawn net."""
    def off(n):
        return places is not None and _is_terminal(n) and not places.get(n)

    inj = emirlib.injections(
        [r for r in resistors if base_net(r[0]) == name
         and not off(r[0]) and not off(r[1])], volts)
    return [(Tap(name, "", (AT, n)), -a) for n, a in inj.items() if n != name]


# --- the drawn net -----------------------------------------------------------

@dataclass
class Spot:
    """One place current must pass: a cut array or a line across a metal
    polygon. `sides`: per side of it, how many of each device key's
    terminals the current of that side comes from, each extracted node
    that may lie there, and PIN where the net's label is; None on a loop or
    on slanted metal. `either`: what may come from any of the sides, one dict
    of that kind for each cut array or node the line touches."""
    layer: str
    box: tuple               # um
    limit: float             # A, for the whole spot
    sides: list | None
    cuts: int | None = None
    width_um: float | None = None
    either: list = field(default_factory=list)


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
        # flat, so that a net is one net and not a piece in each cell
        top.flatten(True)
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
        self.mims = mim.merged()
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

    def _net(self, name, layers=_NODE_LAYERS):
        x, y, lay = self.nodes.get(name, (0, 0, None))
        region = self.regions.get(layers.get(lay))
        if region is None:
            raise EmirError(f"magic's .nodes file gives no place on a wire "
                            f"for net {name}")
        for dx, dy in ((.01, .01), (-.01, -.01), (.01, -.01), (-.01, .01)):
            net = self.l2n.probe_net(region, self.kdb.DPoint(x + dx, y + dy))
            if net is not None:
                return net
        raise EmirError(f"nothing is drawn at ({x:g}, {y:g}) on {lay}, where "
                        f"magic puts net {name}")

    def drawn_cuts(self) -> dict:
        """{gds cut layer: [(its cuts, owners)]}, one entry for each drawn
        net with a cut there, for emirlib.cut_clusters. `owners` is the
        names magic gives the piece: where its .nodes file puts a name, or a
        label on the metal. It is None when the piece has no name, or has a
        label magic does not list: magic may have joined it through a well
        to a net it is not drawn on, so its currents may be any net's."""
        owners = {}                   # cluster_id -> set of names
        for name in self.nodes:
            try:
                net = self._net(name, {**_NODE_LAYERS, **_TAP_LAYERS})
            except EmirError:
                continue              # on a resistor body, or not drawn
            owners.setdefault(net.cluster_id, set()).add(name)
        unlisted = set()
        for name, at in self.labels.items():
            for m, pt in at:
                net = self.l2n.probe_net(self.regions[m], pt)
                if net is None:
                    continue
                if name in self.nodes:
                    owners.setdefault(net.cluster_id, set()).add(name)
                else:
                    unlisted.add(net.cluster_id)
        out = {}
        for circuit in self.l2n.netlist().each_circuit():
            for net in circuit.each_net():
                who = (None if net.cluster_id in unlisted
                       else frozenset(owners.get(net.cluster_id, ())) or None)
                mine = {}
                for name, (cut, *_rest) in self.cuts.items():
                    got = self.l2n.shapes_of_net(net, cut, True)
                    if not got.is_empty():
                        mine.setdefault(cut_gds(name),
                                        self.kdb.Region()).insert(got)
                for gds, cuts in mine.items():
                    out.setdefault(gds, []).append((cuts, who))
        return out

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

    def _polys(self, net):
        """{layer: [merged polygon]} of a net."""
        polys = {}
        for la, r in self.regions.items():
            got = self.l2n.shapes_of_net(net, r, True).merged()
            if not got.is_empty():
                polys[la] = list(got.each())
        return polys

    def node_places(self, name: str, rnodes: dict) -> dict:
        """{extracted node of net `name`: [(polygon, Point)]}, empty for one
        that is off the net's drawing. `rnodes` (emirlib.parse_rnodes) gives
        a node's position and not its layer, so it may be on any polygon
        drawn there or that it is on the edge of (a drain is put on the edge
        of its gate); a device terminal (`.t`) is on the diffusion or poly
        if there is one, unless a MIM capacitor is drawn there: its plates
        are metal."""
        polys = self._polys(self._net(name))
        out = {}
        for n, (x, y) in rnodes.items():
            if base_net(n) != name:
                continue
            hit = {}                  # polygon -> Point
            for dx, dy in ((.01, .01), (-.01, -.01), (.01, -.01),
                           (-.01, .01)):
                pt = self.kdb.Point(round((x + dx) / self.dbu),
                                    round((y + dy) / self.dbu))
                for la, ps in polys.items():
                    for k, p in enumerate(ps):
                        if p.bbox().contains(pt) and p.inside(pt):
                            hit.setdefault((la, k), pt)
            low = [h for h in hit.items() if h[0][0] in ("sd", "poly")]
            if low and _is_terminal(n):
                at = self.kdb.Region(self.kdb.Box(
                    *(round((v + d) / self.dbu) for d in (-.01, .01)
                      for v in (x, y))))
                if self.mims.interacting(at).is_empty():
                    hit = dict(low)
            out[n] = list(hit.items())
        return out

    def spots(self, name: str, keys, i_total: float,
              places=None) -> list:
        """[Spot] of net `name`: every cut array, and every line across its
        metal narrower than `i_total` (A) needs. `keys`: {device key: how
        many devices of the netlist have it on this net}. For a net that
        extresist split `keys` is empty and `places` is node_places()."""
        kdb = self.kdb
        net = self._net(name)
        for m, pt in self.labels.get(name, ()):
            at = kdb.DPoint(pt.x * self.dbu, pt.y * self.dbu)
            other = self.l2n.probe_net(self.regions[m], at)
            if other is not None and other.cluster_id != net.cluster_id:
                raise EmirError(
                    f"the name {name} is also on {m} at ({at.x:g}, {at.y:g}) "
                    f"um that is not joined to the rest of the net")
        polys = self._polys(net)
        on = {}                       # node -> {key: terminals on it}
        for key, n in keys.items():
            found = self.ext.get(key, [])
            if len(found) != n:
                raise EmirError(f"the netlist has {n} {key[0]} of one size "
                                f"on net {name} and its .ext {len(found)}")
            for xy in found:
                node = self._place(key, xy, polys, name)
                row = on.setdefault(node, {})
                row[key] = row.get(key, 0) + 1
        pins = {}                     # node -> [(Point, key)] placed on it
        for m, pt in self.labels.get(name, ()):
            for k, p in enumerate(polys.get(m, [])):
                if p.inside(pt):
                    pins.setdefault((m, k), []).append((pt, PIN))
                    on.setdefault((m, k), {})[PIN] = 1
        for n, at in (places or {}).items():
            key = PIN if n == name else (AT, n)
            for node, pt in at:
                pins.setdefault(node, []).append((pt, key))
                on.setdefault(node, {})[key] = 1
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

        def spot(box, width, sides, either=()):
            um = width * self.dbu
            return Spot(layer, self._um([box]), limit * um * 1e-6, sides,
                        width_um=round(um, 4), either=list(either))

        if not region.is_box() and not poly.is_rectilinear():
            # no straight line across a slanted wire is square to it
            worst = min(bad.each(), key=lambda e: e.distance())
            return [spot(worst.bbox(), worst.distance(), None)]
        mine = [(k, e[3]) for k, e in enumerate(edges) if node in e[1:3]]
        centres = [b.center() for _k, bs in mine for b in bs]
        # a node's place is known to 0.02 um (node_places moves it 0.01)
        tol = round(.02 / self.dbu)
        near = [(kdb.Box(p.x - tol, p.y - tol, p.x + tol, p.y + tol), key)
                for p, key in pins]
        out = []
        for line, box, width in _narrow_lines(
                kdb, poly, centres + [p for p, _key in pins], need):
            parts = kdb.Region(poly) - kdb.Region(line)
            parts.min_coherence = True
            parts = list(parts.merged().each())
            out.append(spot(box, width, *(
                graph.across_line(node, parts, line, mine, near)
                if len(parts) > 1 else (None,))))
        return out


def _narrow_lines(kdb, poly, centres, need):
    """(cutting polygon, its Box, width) of each straight line across a
    rectilinear polygon shorter than `need` (all dbu): upright and level
    ones between any two neighbouring corners, cuts or labels, and the one
    between two inside corners (the neck where two shapes meet at a
    corner)."""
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
    inner = []                        # (x, y, dx, dy of the empty quarter)
    for p in pts:
        empty = [(dx, dy) for dx in (-1, 1) for dy in (-1, 1)
                 if not poly.inside(kdb.Point(p.x + dx, p.y + dy))]
        if len(empty) == 1:
            inner.append((p.x, p.y, *empty[0]))
    inner.sort()
    for k, (px, py, pdx, pdy) in enumerate(inner):
        for qx, qy, qdx, qdy in inner[k + 1:]:
            if qx - px >= need:
                break
            width = math.hypot(qx - px, qy - py)
            # Upright or level, it is a neck only between empty quarters
            # that are beyond its ends and on opposite sides of it: on one
            # side they are where a stub meets a wire, and the lines above
            # cross the stub.
            if qx == px and (pdy, qdy, pdx) != (-1, 1, -qdx):
                continue
            if qy == py and (pdx, qdx, pdy) != (-1, 1, -qdy):
                continue
            if width >= need or not all(
                    poly.inside(kdb.Point(round(px + (qx - px) * f),
                                          round(py + (qy - py) * f)))
                    for f in (.25, .5, .75)):
                continue
            p, q = kdb.Point(px, py), kdb.Point(qx, qy)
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
        """{key: how many of its terminals are on `nodes`}. The pin and an
        extracted node are one thing each, on however many of them."""
        out = {}
        for n in nodes:
            for key, c in self.on.get(n, {}).items():
                out[key] = 1 if _is_one(key) else out.get(key, 0) + c
        return out

    def across_edge(self, k):
        _c, u, v, _b = self.edges[k]
        a = self._reach(u, no_edge=k)
        if v in a:
            return None
        return [self._sum(a), self._sum(self._reach(v, no_edge=k))]

    def across_line(self, node, parts, line, mine, pins=()):
        """(what comes from each of the `parts` that `line` cuts polygon
        `node` into, [what may come from any of them]), or (None,) if current
        can go round the line. What hangs on the polygon by one cut array
        gives each part its share of the cuts; by several, they must all be
        on one part and clear of the line. A cut that the line touches may
        feed any part, and so may one of `pins`, [(Box, key)] of the net's
        labels and extracted nodes on this polygon, that it touches."""
        def part(box):
            """The part `box` is on, -1 for one the line touches."""
            if line.touches(box):
                return -1
            return next((j for j, p in enumerate(parts)
                         if p.inside(box.center())), -1)

        where = {}                    # edge -> [cuts on each part, on line]
        for k, boxes in mine:
            row = where[k] = [0] * (len(parts) + 1)
            for b in boxes:
                row[part(b)] += 1
        sides, either, done = [{} for _ in parts], [], set()
        for box, key in pins:
            j = part(box)
            if j < 0:
                either.append({key: 1})
            else:
                sides[j][key] = 1
        for k, _boxes in mine:
            if k in done:
                continue
            _c, u, v, _b = self.edges[k]
            beyond = self._reach(v if u == node else u, no_node=node)
            hang = [e for e, _bs in mine if set(self.edges[e][1:3]) & beyond]
            done |= set(hang)
            total = [sum(c) for c in zip(*(where[e] for e in hang))]
            n, on_line = sum(total), total.pop()
            if len(hang) > 1 and (on_line or sum(map(bool, total)) > 1):
                return (None,)
            got = self._sum(beyond)
            for side, t in zip(sides, total):
                if t:
                    for key, c in got.items():
                        side[key] = side.get(key, 0) + c * t / n
            if on_line:
                either.append({key: c * on_line / n
                               for key, c in got.items()})
        return sides, either


def _is_one(key) -> bool:
    """Whether `key` is one thing (the pin, an extracted node), not a kind of
    device of which a net can have several."""
    return key == PIN or key[0] == AT


# --- judging -----------------------------------------------------------------

def judge(rows: list, spots: list, weights, limits: dict) -> list:
    """[(ratio, A, Spot)] of a net's spots, worst first, from the currents
    `rows` ([(Tap, A)]) of its terminals."""
    return sorted(((high / s.limit, high, s) for s, high, _low in bounds(
        rows, spots, weights, limits)), key=lambda r: -r[0])


def bounds(rows: list, spots: list, weights, limits: dict) -> list:
    """[(Spot, A, low)] of a net's spots, from the currents `rows` of its
    terminals: the most each can carry, one number (stat), and the least
    (three) that must cross it. `low` is None where that is not known: on a
    loop, where the pin is on neither side or both, and on a line, which
    nothing asks it of."""
    import numpy as np

    whole = stat(whole_current(rows), weights, limits)
    shape = np.shape(np.asarray(rows[0][1], dtype=float))
    by_key, loose = {}, np.zeros(shape)
    for t, i in rows:
        if t.key is None:
            loose = loose + np.abs(np.asarray(i, dtype=float))
        else:
            by_key.setdefault(t.key, []).append(np.asarray(i, dtype=float))
    # Devices of one key (same nets, same size) cannot be told apart: each
    # place gets the largest current of them, and what that can be wrong by
    # is added to every spot.
    row = {key: j for j, key in enumerate(by_key)}
    each = np.zeros((len(row), *shape))
    for key, xs in by_key.items():
        a = np.array(xs)
        each[row[key]] = np.take_along_axis(
            a, np.abs(a).argmax(axis=0)[None, ...], axis=0)[0]
        loose = loose + (a.max(axis=0) - a.min(axis=0)) * len(xs)
    nodes = [key for key in row if key[0] == AT]
    size = np.abs(each) if nodes else None
    # the pin takes what all the others leave over
    row[PIN] = len(row)
    each = np.concatenate([each, -sum(
        np.asarray(i, dtype=float) for _t, i in rows)[None, ...]])
    out = []
    for s in spots:
        i, low = whole, None
        if s.sides is not None:
            # the last rows of `share` are what may be on any side
            share = np.zeros((len(s.sides) + len(s.either), len(row)))
            for j, side in enumerate([*s.sides, *s.either]):
                for key, c in side.items():
                    if key in row:
                        share[j, row[key]] = min(c, 1.0) if _is_one(key) else c
            # an extracted node is on one side of the spot; one that may be
            # on more than one, or is on none, adds its size
            lost = np.zeros(len(row) - 1)
            for key in nodes:
                k = row[key]
                if abs(share[:, k].sum() - 1.0) > 1e-6:
                    share[:, k], lost[k] = 0.0, 1.0
            pick = max
            if abs(share[:, -1].sum() - 1.0) > 1e-6:
                # Labels in more than one place, or none: how the pin's
                # current is parted is not known. No more than the larger
                # side's sum without it can cross.
                share[:, -1] = 0.0
            elif len(s.sides) == 2:
                # all is placed but for the slack: what comes from one side
                # is what goes to the other, so either will do
                pick = min
            flow = np.tensordot(share, each, 1)
            slack = loose if not lost.any() else loose + np.tensordot(
                lost, size, 1)
            # from nothing to all of it: half, give or take half
            half = flow[len(s.sides):] / 2
            if len(half):
                slack = slack + np.abs(half).sum(axis=0)
            crossing = [three(flow[j] + half.sum(axis=0), weights)
                        for j in range(len(s.sides))]
            slack = three(slack, weights)
            i = min(whole, one(slack, weights, limits) + pick(
                one(c, weights, limits) for c in crossing))
            if pick is min and s.cuts is not None:
                # mean |I|, rms and peak each obey |a| - |b| <= |a + b|
                low = min((tuple(max(a - b, 0.0) for a, b in zip(c, slack))
                           for c in crossing),
                          key=lambda c: one(c, weights, limits))
        out.append((s, i, low))
    return out
